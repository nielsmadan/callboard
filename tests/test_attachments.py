import errno
import hashlib
import io
import os
import signal
import sqlite3
import stat
import time
from collections.abc import Buffer, Callable, Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import IO, Any

import pytest

import callboard.attachments as attachments_module
from callboard.attachments import TEMP_PREFIX, media_type, prune, store_blob
from callboard.errors import CallboardError
from callboard.paths import attachments_dir, config_path, store_path
from callboard.store import open_store
from helpers import CLOCK, Callboard, FakeBellhop, rows, seed

pytestmark = pytest.mark.usefixtures("ringing")

PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489")
BINARY = bytes(range(256)) * 9
GET = ("--as", "nanna", "attachment", "get", "at_000000000002")


@pytest.fixture(autouse=True)
def people() -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("niels", None))


@pytest.fixture
def files(tmp_path: Path) -> dict[str, Path]:
    made = {
        "notes.txt": "line one\nline two ünïcode\n".encode(),
        "pixel.png": PNG,
        "blob.bin": BINARY,
    }
    directory = tmp_path / "src"
    directory.mkdir()
    for name, content in made.items():
        (directory / name).write_bytes(content)
    return {name: directory / name for name in made}


def _blobs() -> list[str]:
    directory = attachments_dir(os.environ)
    return sorted(entry.name for entry in directory.iterdir()) if directory.exists() else []


def _limit(limit: object) -> None:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"max_attachment_bytes = {limit}\n")


def test_files_round_trip_byte_identical(
    cb: Callboard, files: dict[str, Path], tmp_path: Path
) -> None:
    attach = [arg for path in files.values() for arg in ("--attach", str(path))]
    assert cb("--as", "enki", "dm", "nanna", "three files", *attach).code == 0
    listed = cb("--as", "nanna", "read", "@enki", "--json").json()["messages"][0]["attachments"]
    assert [(item["filename"], item["media_type"], item["size"]) for item in listed] == [
        ("notes.txt", "text/plain", files["notes.txt"].stat().st_size),
        ("pixel.png", "image/png", len(PNG)),
        ("blob.bin", "application/octet-stream", len(BINARY)),
    ]
    for item in listed:
        original = files[item["filename"]].read_bytes()
        stored = Path(item["path"])
        assert stored.read_bytes() == original
        assert stored.name == hashlib.sha256(original).hexdigest()
        assert stat.S_IMODE(stored.stat().st_mode) == 0o400
        assert cb("--as", "nanna", "attachment", "get", item["id"]).out == f"{stored}\n"
        out = tmp_path / f"copy-{item['filename']}"
        assert cb("--as", "nanna", "attachment", "get", item["id"], "--out", str(out)).code == 0
        assert out.read_bytes() == original
        assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_the_same_file_twice_is_stored_once(cb: Callboard, files: dict[str, Path]) -> None:
    png = str(files["pixel.png"])
    assert cb("--as", "enki", "dm", "nanna", "a", "--attach", png, "--attach", png).code == 0
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "ops", "b", "--attach", png).code == 0
    assert _blobs() == [hashlib.sha256(PNG).hexdigest()]
    assert rows("SELECT count(*), count(DISTINCT id) FROM attachments") == [(3, 3)]


def test_every_send_command_takes_attachments(cb: Callboard, files: dict[str, Path]) -> None:
    txt = str(files["notes.txt"])
    assert (
        cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", "s", "--attach", txt).code
        == 0
    )
    assert cb("--as", "nanna", "mail", "reply", "cb_000000000001", "--attach", txt).code == 0
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "ops", "--attach", txt).code == 0
    assert cb("--as", "enki", "dm", "nanna", "--attach", txt).code == 0
    assert (
        rows(
            "SELECT m.body, count(a.id) FROM messages m JOIN attachments a ON a.message_id = m.id GROUP BY m.seq"
        )
        == [("", 1)] * 4
    )


def test_a_missing_path_is_refused_before_anything_is_stored(
    cb: Callboard, files: dict[str, Path], tmp_path: Path
) -> None:
    missing = tmp_path / "nope.txt"
    result = cb(
        "--as",
        "enki",
        "dm",
        "nanna",
        "hi",
        "--attach",
        str(files["blob.bin"]),
        "--attach",
        str(missing),
    )
    assert result == (
        2,
        "",
        f"callboard: --attach: cannot read {missing}: No such file or directory\n",
    )
    assert rows("SELECT count(*) FROM messages") == [(0,)]
    assert _blobs() == []


def test_a_directory_is_refused(cb: Callboard, tmp_path: Path) -> None:
    result = cb("--as", "enki", "dm", "nanna", "hi", "--attach", str(tmp_path))
    assert result == (2, "", f"callboard: --attach: {tmp_path} is not a regular file\n")


def test_a_file_over_the_limit_is_refused(cb: Callboard, files: dict[str, Path]) -> None:
    _limit(100)
    result = cb("--as", "enki", "dm", "nanna", "hi", "--attach", str(files["blob.bin"]))
    assert result == (
        2,
        "",
        f"callboard: --attach: {files['blob.bin']} is larger than 100 bytes\n",
    )
    assert rows("SELECT count(*) FROM messages") == [(0,)]
    assert _blobs() == []
    assert cb("--as", "enki", "dm", "nanna", "hi", "--attach", str(files["pixel.png"])).code == 0


@pytest.mark.parametrize("limit", ["0", '"big"', "true"])
def test_an_invalid_limit_is_a_config_error(
    cb: Callboard, files: dict[str, Path], limit: str
) -> None:
    _limit(limit)
    result = cb("--as", "enki", "dm", "nanna", "hi", "--attach", str(files["pixel.png"]))
    assert result.code == 2
    assert result.err.startswith(f"callboard: {config_path(os.environ)}: max_attachment_bytes must")


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("max_attachment_byte = 10\n", "key 'max_attachment_byte'"),
        ("a = 1\nb = 2\n", "keys 'a', 'b'"),
    ],
)
def test_an_unknown_config_key_is_a_config_error_naming_it(
    cb: Callboard, text: str, named: str
) -> None:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    result = cb("--as", "enki", "dm", "nanna", "hi", "--json")
    assert (result.code, result.json()["error"]) == (
        2,
        {"code": "invalid_config", "message": f"{path}: unknown {named}"},
    )


def test_an_unreadable_source_leaves_no_message_and_no_temp_file(
    cb: Callboard, files: dict[str, Path]
) -> None:
    files["blob.bin"].chmod(0o000)
    try:
        result = cb("--as", "enki", "dm", "nanna", "hi", "--attach", str(files["blob.bin"]))
    finally:
        files["blob.bin"].chmod(0o600)
    assert result == (
        2,
        "",
        f"callboard: --attach: cannot copy {files['blob.bin']}: Permission denied\n",
    )
    assert rows("SELECT count(*) FROM messages") == [(0,)]
    assert [name for name in _blobs() if name.startswith(TEMP_PREFIX)] == []


class _Breaking(io.BytesIO):
    def read(self, size: int | None = -1) -> bytes:
        if self.tell():
            raise OSError("device went away")
        return super().read(size)


def test_a_failed_copy_removes_its_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("callboard.attachments.CHUNK_BYTES", 16)
    with pytest.raises(OSError, match="device went away"):
        store_blob(_Breaking(BINARY), tmp_path / "blobs", 10_000, "x")
    assert list((tmp_path / "blobs").iterdir()) == []


def test_a_stream_growing_past_the_limit_is_refused_and_cleaned_up(tmp_path: Path) -> None:
    with pytest.raises(CallboardError) as caught:
        store_blob(io.BytesIO(BINARY), tmp_path / "blobs", 100, "grown.bin")
    assert (caught.value.exit_code, str(caught.value)) == (
        2,
        "--attach: grown.bin is larger than 100 bytes",
    )
    assert list((tmp_path / "blobs").iterdir()) == []


class _Rewritten(io.FileIO):
    def read(self, size: int | None = -1) -> bytes:
        chunk = super().read(size)
        if self.tell() == len(chunk):
            with open(self.name, "r+b") as other:
                other.truncate(200)
                other.seek(0, io.SEEK_END)
                other.write(b"Z" * 50)
        return chunk


def test_a_source_changing_during_the_copy_yields_a_blob_matching_its_hash(
    tmp_path: Path, files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("callboard.attachments.CHUNK_BYTES", 64)
    source = files["blob.bin"]
    with _Rewritten(source, "rb") as stream:
        blob = store_blob(stream, tmp_path / "blobs", 10_000, "x")
    stored = (tmp_path / "blobs" / blob.sha256).read_bytes()
    assert hashlib.sha256(stored).hexdigest() == blob.sha256
    assert (len(stored), blob.size) == (250, 250)
    assert stored == BINARY[:200] + b"Z" * 50


def _age(seconds: int) -> None:
    then = datetime.fromisoformat(CLOCK).timestamp() - seconds
    for entry in attachments_dir(os.environ).iterdir():
        os.utime(entry, (then, then))


@pytest.fixture
def refuses_message_insert() -> None:
    with closing(sqlite3.connect(store_path(os.environ))) as conn, conn:
        conn.execute(
            "CREATE TRIGGER refuse_insert BEFORE INSERT ON messages WHEN NEW.body = 'lost'"
            " BEGIN SELECT RAISE(ABORT, 'message insert failed'); END"
        )


def test_an_invalid_parent_is_refused_before_copying_an_attachment(
    cb: Callboard,
    files: dict[str, Path],
) -> None:
    result = cb(
        "--as",
        "enki",
        "dm",
        "nanna",
        "lost",
        "--reply-to",
        "cb_0000000000ff",
        "--attach",
        str(files["blob.bin"]),
    )
    assert result == (3, "", "callboard: --reply-to: no message cb_0000000000ff\n")
    assert _blobs() == []


@pytest.mark.usefixtures("refuses_message_insert")
def test_a_failed_insert_leaves_a_blob_that_prune_removes(
    cb: Callboard, files: dict[str, Path], bellhop: FakeBellhop
) -> None:
    kept = cb("--as", "enki", "dm", "nanna", "kept", "--attach", str(files["pixel.png"]))
    assert kept.code == 0
    failed = cb(
        "--as",
        "enki",
        "dm",
        "nanna",
        "lost",
        "--attach",
        str(files["blob.bin"]),
    )
    assert failed == (1, "", "callboard: store error: message insert failed\n")
    orphan = hashlib.sha256(BINARY).hexdigest()
    assert _blobs() == sorted([hashlib.sha256(PNG).hexdigest(), orphan])
    assert rows("SELECT count(*) FROM messages") == [(1,)]
    stale_temp = attachments_dir(os.environ) / f"{TEMP_PREFIX}crashed"
    stale_temp.write_bytes(b"half")
    _age(59 * 60)
    fresh = cb("doctor", "--prune", "--json").json()["pruned"]
    assert fresh == {"blobs": 0, "blob_bytes": 0, "temp_files": 0, "wal_truncated": True}
    _age(61 * 60)
    wal = Path(f"{store_path(os.environ)}-wal")
    with closing(sqlite3.connect(store_path(os.environ))) as holder:
        holder.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('anu', 'human', 't')"
        )
        holder.commit()
        assert wal.stat().st_size > 0
        result = cb("doctor", "--prune")
        assert wal.stat().st_size == 0
    assert result.code == 0
    assert result.out.splitlines()[-1] == (
        f"pruned 1 unreferenced attachment files ({len(BINARY)} bytes) and 1 temp files;"
        " truncated the WAL"
    )
    assert _blobs() == [hashlib.sha256(PNG).hexdigest()]


def test_prune_is_skipped_without_a_healthy_store(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "empty"))
    result = cb("doctor", "--prune", "--json")
    assert result.json()["pruned"] is None


def test_read_and_history_list_attachments_in_text(cb: Callboard, files: dict[str, Path]) -> None:
    assert (
        cb("--as", "enki", "dm", "nanna", "see file", "--attach", str(files["pixel.png"])).code == 0
    )
    stored = attachments_dir(os.environ) / hashlib.sha256(PNG).hexdigest()
    expected = (
        "cb_000000000001  2026-11-14T09:00:00Z  enki: see file\n"
        f"  attachment at_000000000002  pixel.png  image/png  {len(PNG)} bytes  {stored}\n"
    )
    assert cb("--as", "nanna", "history", "@enki").out == expected
    assert cb("--as", "nanna", "read", "@enki").out == expected


def test_attachment_get_refusals(cb: Callboard, files: dict[str, Path], tmp_path: Path) -> None:
    assert cb("--as", "enki", "dm", "nanna", "f", "--attach", str(files["pixel.png"])).code == 0
    assert cb("--as", "niels", "attachment", "get", "at_000000000002") == (
        3,
        "",
        "callboard: 'niels' is not a member of dm:enki:nanna\n",
    )
    assert cb("--as", "nanna", "attachment", "get", "at_0000000000ff") == (
        3,
        "",
        "callboard: no attachment at_0000000000ff\n",
    )
    existing = tmp_path / "exists.png"
    existing.write_bytes(b"keep")
    assert cb("--as", "nanna", "attachment", "get", "at_000000000002", "--out", str(existing)) == (
        2,
        "",
        f"callboard: --out: {existing} already exists\n",
    )
    assert existing.read_bytes() == b"keep"
    stored = attachments_dir(os.environ) / hashlib.sha256(PNG).hexdigest()
    stored.unlink()
    assert cb("--as", "nanna", "attachment", "get", "at_000000000002") == (
        1,
        "",
        f"callboard: attachment at_000000000002 is missing its file {stored}\n",
    )


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("a.txt", "text/plain"),
        ("a.PNG", "image/png"),
        ("a.json", "application/json"),
        ("noext", "application/octet-stream"),
        ("a.tar.gz", "application/gzip"),
        ("d.json.gz", "application/gzip"),
        ("a.tar.xz", "application/x-xz"),
        ("a.txt.bz2", "application/x-bzip2"),
    ],
)
def test_media_types(filename: str, expected: str) -> None:
    assert media_type(filename) == expected


def test_out_into_a_directory_is_refused_clearly(
    cb: Callboard, files: dict[str, Path], tmp_path: Path
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "f", "--attach", str(files["pixel.png"])).code == 0
    assert cb("--as", "nanna", "attachment", "get", "at_000000000002", "--out", str(tmp_path)) == (
        2,
        "",
        f"callboard: --out: {tmp_path} is a directory; name a file\n",
    )


@pytest.mark.usefixtures("refuses_message_insert")
def test_reusing_a_blob_refreshes_it_so_prune_keeps_it(
    cb: Callboard, files: dict[str, Path]
) -> None:
    png = str(files["pixel.png"])
    failed = cb("--as", "enki", "dm", "nanna", "lost", "--attach", png, "--json")
    assert (failed.code, failed.json()["error"]["code"]) == (1, "store_unavailable")
    stored = attachments_dir(os.environ) / hashlib.sha256(PNG).hexdigest()
    os.utime(stored, (1_000_000_000, 1_000_000_000))
    assert cb("--as", "enki", "dm", "nanna", "kept", "--attach", png).code == 0
    assert stored.stat().st_mtime > 1_000_000_000


def test_prune_reports_a_wal_it_could_not_truncate(
    cb: Callboard, files: dict[str, Path], bellhop: FakeBellhop
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "f", "--attach", str(files["pixel.png"])).code == 0
    wal = Path(f"{store_path(os.environ)}-wal")
    with closing(sqlite3.connect(store_path(os.environ), isolation_level=None)) as reader:
        reader.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('anu', 'human', 't')"
        )
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM participants").fetchone()
        started = time.monotonic()
        result = cb("doctor", "--prune", "--json")
        elapsed = time.monotonic() - started
        assert wal.stat().st_size > 0
        reader.execute("COMMIT")
    assert result.json()["pruned"]["wal_truncated"] is False
    assert elapsed < 10


def test_a_stored_blob_edited_in_place_is_restored_by_the_next_send(tmp_path: Path) -> None:
    directory = tmp_path / "blobs"
    first = store_blob(io.BytesIO(PNG), directory, 10_000, "x")
    stored = directory / first.sha256
    stored.chmod(0o600)
    stored.write_bytes(b"edited")
    second = store_blob(io.BytesIO(PNG), directory, 10_000, "x")
    assert second == first
    assert stored.read_bytes() == PNG
    assert stat.S_IMODE(stored.stat().st_mode) == 0o400
    assert [entry.name for entry in directory.iterdir()] == [first.sha256]


def test_prune_keeps_an_orphan_a_send_refreshed_after_prune_looked_at_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "blobs"
    blob = store_blob(io.BytesIO(PNG), directory, 10_000, "x")
    stored = directory / blob.sha256
    os.utime(stored, (1_000_000_000, 1_000_000_000))
    real_age = attachments_module._age

    def refreshed_meanwhile(path: Path, now: float) -> tuple[float, int] | None:
        found = real_age(path, now)
        if path == stored:
            store_blob(io.BytesIO(PNG), directory, 10_000, "x")
        return found

    monkeypatch.setattr("callboard.attachments._age", refreshed_meanwhile)
    with closing(open_store(tmp_path / "store.sqlite")) as conn:
        pruned = prune(conn, directory, time.time())
    assert (pruned.blobs, stored.read_bytes()) == (0, PNG)
    assert [entry.name for entry in directory.iterdir()] == [blob.sha256]


@pytest.mark.parametrize(
    "argv",
    [
        ("dm", "ghost", "x"),
        ("group", "send", "nope", "x"),
        ("mail", "send", "--to", "ghost", "--subject", "s", "x"),
        ("mail", "reply", "cb_0000000000ff", "x"),
    ],
)
def test_cheap_checks_run_before_anything_is_copied(
    cb: Callboard, files: dict[str, Path], argv: tuple[str, ...]
) -> None:
    result = cb("--as", "enki", *argv, "--attach", str(files["blob.bin"]))
    assert result.code == 3
    assert _blobs() == []


def test_control_characters_in_filenames_cannot_forge_lines(cb: Callboard, tmp_path: Path) -> None:
    sneaky = tmp_path / "a\nfake line\x1b[31m.txt"
    sneaky.write_text("x")
    assert cb("--as", "enki", "dm", "nanna", "see", "--attach", str(sneaky)).code == 0
    lines = cb("--as", "nanna", "read", "@enki").out.splitlines()
    assert len(lines) == 2
    assert "  a\\nfake line\\x1b[31m.txt  " in lines[1]
    listed = cb("--as", "nanna", "history", "@enki", "--json").json()["messages"][0]
    assert listed["attachments"][0]["filename"] == "a\nfake line\x1b[31m.txt"


@pytest.fixture
def sent(cb: Callboard, files: dict[str, Path]) -> Path:
    assert cb("--as", "enki", "dm", "nanna", "f", "--attach", str(files["blob.bin"])).code == 0
    return attachments_dir(os.environ) / hashlib.sha256(BINARY).hexdigest()


def _open_with(monkeypatch: pytest.MonkeyPatch, target: type[io.FileIO]) -> None:
    def opened(
        path: str | int,
        mode: str,
        buffering: int = -1,
        *,
        opener: Callable[[str, int], int] | None = None,
    ) -> io.FileIO:
        return target(path, mode, opener=opener)

    monkeypatch.setattr("callboard.cli.reading.open", opened, raising=False)


def _fail_after_ten_bytes(monkeypatch: pytest.MonkeyPatch, fail: Callable[[], None]) -> None:
    class Target(io.FileIO):
        def write(self, data: Buffer, /) -> int:
            if self.tell():
                fail()
            return super().write(memoryview(data)[:10])

    _open_with(monkeypatch, Target)


def _fail_first_close(monkeypatch: pytest.MonkeyPatch, fail: Callable[[], None]) -> None:
    pending = [fail]

    class Target(io.FileIO):
        def close(self) -> None:
            super().close()
            if pending:
                pending.pop()()

    _open_with(monkeypatch, Target)


def _disk_full() -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def _interrupt() -> None:
    raise KeyboardInterrupt


def test_a_failed_out_copy_leaves_no_partial_file(
    cb: Callboard, sent: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "copy.bin"
    _fail_after_ten_bytes(monkeypatch, _disk_full)
    assert cb(*GET, "--out", str(out)) == (
        2,
        "",
        f"callboard: --out: cannot write {out}: No space left on device\n",
    )
    assert not out.exists()


def test_an_out_that_cannot_be_created_is_an_out_error(
    cb: Callboard, sent: Path, tmp_path: Path
) -> None:
    out = tmp_path / "absent" / "copy.bin"
    assert cb(*GET, "--out", str(out)) == (
        2,
        "",
        f"callboard: --out: cannot write {out}: No such file or directory\n",
    )


def test_a_stored_file_that_cannot_be_opened_is_named(
    cb: Callboard, sent: Path, tmp_path: Path
) -> None:
    out = tmp_path / "copy.bin"
    sent.chmod(0)
    message = f"attachment at_000000000002: cannot read its file {sent}: Permission denied"
    assert cb(*GET, "--out", str(out)) == (1, "", f"callboard: {message}\n")
    failed = cb(*GET, "--out", str(out), "--json")
    assert (failed.code, failed.json()["error"]["code"]) == (1, "attachment_missing")
    assert not out.exists()


def test_an_unreadable_attachments_folder_is_a_stored_file_error(
    cb: Callboard, sent: Path, tmp_path: Path
) -> None:
    sent.parent.chmod(0)
    try:
        failed = cb(*GET, "--out", str(tmp_path / "copy.bin"))
    finally:
        sent.parent.chmod(0o700)
    message = f"attachment at_000000000002: cannot read its file {sent}: Permission denied"
    assert failed == (1, "", f"callboard: {message}\n")


def test_a_read_failure_during_the_copy_names_the_stored_file(
    cb: Callboard, sent: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "copy.bin"
    copied: list[bytes] = []
    real_open = Path.open

    class Source(io.FileIO):
        def read(self, size: int | None = -1, /) -> bytes:
            if self.tell():
                copied.append(out.read_bytes())
                raise OSError(errno.EIO, "Input/output error")
            return super().read(10) or b""

    def opened(
        path: Path,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> IO[Any]:
        if path == sent:
            return Source(path, mode)
        return real_open(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", opened)
    failed = cb(*GET, "--out", str(out))
    message = f"attachment at_000000000002: cannot read its file {sent}: Input/output error"
    assert failed == (1, "", f"callboard: {message}\n")
    assert copied == [BINARY[:10]]
    assert not out.exists()


def test_an_interrupted_out_copy_can_be_retried(cb: Callboard, sent: Path, tmp_path: Path) -> None:
    out = tmp_path / "copy.bin"
    with pytest.MonkeyPatch.context() as patched:
        _fail_after_ten_bytes(patched, _interrupt)
        with pytest.raises(KeyboardInterrupt):
            cb(*GET, "--out", str(out))
    assert not out.exists()
    assert cb(*GET, "--out", str(out)).code == 0
    assert out.read_bytes() == BINARY


@pytest.fixture(params=[set(), {signal.SIGUSR1}], ids=["empty", "usr1"])
def caller_mask(request: pytest.FixtureRequest) -> Iterator[set[signal.Signals]]:
    handler = signal.signal(signal.SIGINT, signal.default_int_handler)
    original = signal.pthread_sigmask(signal.SIG_SETMASK, request.param)
    try:
        yield request.param
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, original)
        signal.signal(signal.SIGINT, handler)


def _signal_mask() -> set[int]:
    return set(signal.pthread_sigmask(signal.SIG_BLOCK, set()))


def _interrupt_when_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    def opener(path: str, flags: int) -> int:
        try:
            return os.open(path, flags, 0o600)
        finally:
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr("callboard.cli.reading._private", opener)


def test_an_interrupt_as_the_out_file_is_created_leaves_nothing(
    cb: Callboard, sent: Path, tmp_path: Path, caller_mask: set[signal.Signals]
) -> None:
    out = tmp_path / "copy.bin"
    with pytest.MonkeyPatch.context() as patched:
        _interrupt_when_opened(patched)
        with pytest.raises(KeyboardInterrupt):
            cb(*GET, "--out", str(out))
    assert not out.exists()
    assert _signal_mask() == caller_mask
    assert cb(*GET, "--out", str(out)).code == 0
    assert out.read_bytes() == BINARY


def test_a_second_interrupt_during_cleanup_still_removes_the_partial_file(
    cb: Callboard,
    sent: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_mask: set[signal.Signals],
) -> None:
    out = tmp_path / "copy.bin"
    real_lstat = os.lstat
    interrupted: list[str] = []

    def lstat(path: str) -> os.stat_result:
        if path == str(out):
            interrupted.append(path)
            signal.raise_signal(signal.SIGINT)
        return real_lstat(path)

    _fail_after_ten_bytes(monkeypatch, _interrupt)
    monkeypatch.setattr("callboard.cli.reading.os.lstat", lstat)
    with pytest.raises(KeyboardInterrupt):
        cb(*GET, "--out", str(out))
    assert interrupted == [str(out)]
    assert not out.exists()
    assert _signal_mask() == caller_mask


def test_an_interrupt_as_an_existing_out_is_refused_keeps_it(
    cb: Callboard,
    sent: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_mask: set[signal.Signals],
) -> None:
    out = tmp_path / "copy.bin"
    out.write_bytes(b"keep")
    _interrupt_when_opened(monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        cb(*GET, "--out", str(out))
    assert out.read_bytes() == b"keep"
    assert _signal_mask() == caller_mask


def test_out_copies_under_the_callers_signal_mask(
    cb: Callboard,
    sent: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_mask: set[signal.Signals],
) -> None:
    while_writing: list[set[int]] = []

    class Target(io.FileIO):
        def write(self, data: Buffer, /) -> int:
            while_writing.append(_signal_mask())
            return super().write(data)

    _open_with(monkeypatch, Target)
    out = tmp_path / "copy.bin"
    assert cb(*GET, "--out", str(out)).code == 0
    assert while_writing == [caller_mask]
    assert cb(*GET, "--out", str(out)).code == 2
    assert _signal_mask() == caller_mask


@pytest.mark.parametrize("fail_when", [_fail_after_ten_bytes, _fail_first_close])
def test_a_failed_out_copy_keeps_a_file_that_replaced_it(
    cb: Callboard,
    sent: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_when: Callable[[pytest.MonkeyPatch, Callable[[], None]], None],
) -> None:
    out = tmp_path / "copy.bin"

    def replaced() -> None:
        other = tmp_path / "other"
        other.write_bytes(b"keep")
        other.replace(out)
        _disk_full()

    fail_when(monkeypatch, replaced)
    assert cb(*GET, "--out", str(out)).code == 2
    assert out.read_bytes() == b"keep"


def test_an_out_that_fails_to_close_leaves_no_partial_file(
    cb: Callboard, sent: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "copy.bin"
    _fail_first_close(monkeypatch, _disk_full)
    assert cb(*GET, "--out", str(out)) == (
        2,
        "",
        f"callboard: --out: cannot write {out}: No space left on device\n",
    )
    assert not out.exists()


@pytest.mark.parametrize(("step", "code"), [(100, 0), (0, 2)])
def test_short_writes_advance_and_no_progress_is_an_error(
    cb: Callboard,
    sent: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: int,
    code: int,
) -> None:
    class Target(io.FileIO):
        def write(self, data: Buffer, /) -> int:
            return super().write(memoryview(data)[:step])

    _open_with(monkeypatch, Target)
    out = tmp_path / "copy.bin"
    result = cb(*GET, "--out", str(out))
    assert result.code == code
    if code:
        assert result.err == f"callboard: --out: cannot write {out}: no bytes were written\n"
        assert not out.exists()
    else:
        assert out.read_bytes() == BINARY


def test_a_partial_copy_that_cannot_be_removed_is_reported(
    cb: Callboard, sent: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "locked"
    folder.mkdir()
    out = folder / "copy.bin"

    def locked() -> None:
        folder.chmod(0o500)
        _disk_full()

    _fail_after_ten_bytes(monkeypatch, locked)
    try:
        failed = cb(*GET, "--out", str(out))
    finally:
        folder.chmod(0o700)
    assert failed == (
        2,
        "",
        (
            f"callboard: --out: cannot remove partial copy {out}: Permission denied\n"
            f"callboard: --out: cannot write {out}: No space left on device\n"
        ),
    )


def test_an_argument_that_is_not_utf8_copies_nothing(cb: Callboard, files: dict[str, Path]) -> None:
    result = cb("--as", "enki", "dm", "nanna", "x\udcff", "--attach", str(files["pixel.png"]))
    assert (result.code, result.err) == (2, "callboard: an argument is not valid UTF-8 text\n")
    assert sorted(attachments_dir(os.environ).glob("*")) == []


def test_attachment_get_prints_json(cb: Callboard, files: dict[str, Path], tmp_path: Path) -> None:
    assert cb("--as", "enki", "dm", "nanna", "f", "--attach", str(files["pixel.png"])).code == 0
    stored = attachments_dir(os.environ) / hashlib.sha256(PNG).hexdigest()
    item = {
        "id": "at_000000000002",
        "filename": "pixel.png",
        "media_type": "image/png",
        "size": len(PNG),
        "path": str(stored),
    }
    ok = {"schema_version": 1, "status": "ok", "warnings": []}
    shown = cb("--as", "nanna", "attachment", "get", "at_000000000002", "--json").json()
    assert shown == {**ok, "attachment": item, "out": None}
    out = tmp_path / "copy.png"
    copied = cb(
        "--as", "nanna", "attachment", "get", "at_000000000002", "--out", str(out), "--json"
    )
    assert copied.json() == {**ok, "attachment": item, "out": str(out)}


def test_prune_puts_back_a_blob_an_interrupted_prune_left_aside(tmp_path: Path) -> None:
    directory = tmp_path / "blobs"
    blob = store_blob(io.BytesIO(PNG), directory, 10_000, "x")
    (directory / blob.sha256).rename(directory / f".tmp-prune-{blob.sha256}")
    with closing(open_store(tmp_path / "store.sqlite")) as conn:
        prune(conn, directory, time.time())
    assert [entry.name for entry in directory.iterdir()] == [blob.sha256]


def test_a_prune_interrupted_while_holding_a_blob_puts_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "blobs"
    blob = store_blob(io.BytesIO(PNG), directory, 10_000, "x")
    os.utime(directory / blob.sha256, (1_000_000_000, 1_000_000_000))

    def interrupted(path: Path, now: float) -> int | None:
        raise KeyboardInterrupt

    monkeypatch.setattr("callboard.attachments._remove_if_stale", interrupted)
    with closing(open_store(tmp_path / "store.sqlite")) as conn, pytest.raises(KeyboardInterrupt):
        prune(conn, directory, time.time())
    assert (directory / blob.sha256).read_bytes() == PNG


def test_attachment_get_reports_a_relative_out_as_absolute(
    cb: Callboard, files: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "f", "--attach", str(files["pixel.png"])).code == 0
    monkeypatch.chdir(tmp_path)
    copied = cb(
        "--as", "nanna", "attachment", "get", "at_000000000002", "--out", "rel.png", "--json"
    )
    assert copied.json()["out"] == str(Path.cwd() / "rel.png")
