import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard import store
from callboard.bellhop_client import BellhopTimeout
from callboard.cli import redaction
from callboard.errors import CallboardError
from callboard.paths import store_path
from callboard.store import MIGRATIONS, migrate, open_store
from helpers import Callboard, FakeBellhop, rows, seed


def test_preview_apply_and_repeat_use_only_synthetic_data(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = store_path(os.environ)
    before = path.read_bytes()
    preview = cb("admin", "redact", "cb_000000000001", "--json")
    assert preview.code == 0
    assert preview.json()["mode"] == "preview"
    assert preview.json()["message_count"] == 1
    assert path.read_bytes() == before
    assert "synthetic-canary" not in preview.out + preview.err
    applied = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert applied.code == 0
    assert applied.json()["outcome"] == "committed_now"
    assert applied.json()["changed_this_run"] is True
    assert applied.json()["verification"]["tombstone"] is True
    assert rows("SELECT body FROM messages") == [("[redacted]",)]
    assert "synthetic-canary" not in applied.out + applied.err
    repeat = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert repeat.code == 1
    assert repeat.json()["applied"] is True
    assert repeat.json()["outcome"] == "already_redacted"
    assert repeat.json()["changed_this_run"] is False
    assert repeat.json()["verification"]["original_scan"] == "not_repeated"
    repeat_text = cb("admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance")
    assert repeat_text.code == 1
    assert (
        "already redacted; maintenance operator-attested; verification partial" in repeat_text.err
    )
    assert "original-content scan not repeated" in repeat_text.err


def test_missing_store_preview_does_not_create_it(cb: Callboard) -> None:
    path = store_path(os.environ)
    result = cb("admin", "redact", "cb_000000000001", "--json")
    assert result.code == 3
    assert not Path(path).exists()


def test_empty_private_store_preview_does_not_initialize_it(cb: Callboard) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True, mode=0o700)
    path.touch(mode=0o600)
    result = cb("admin", "redact", "cb_000000000001", "--json")
    assert result.code == 3
    assert path.read_bytes() == b""
    assert sorted(item.name for item in path.parent.iterdir()) == [path.name]


def test_nonprivate_store_is_refused_without_changing_permissions_or_files(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = store_path(os.environ)
    lock = path.with_name(path.name + ".export-lock")
    lock.unlink(missing_ok=True)
    path.parent.chmod(0o755)
    before = path.read_bytes()
    names = sorted(item.name for item in path.parent.iterdir())
    for args in (
        (),
        (
            "--apply",
            "--acknowledge-maintenance",
        ),
    ):
        result = cb("admin", "redact", "cb_000000000001", "--json", *args)
        assert result.code == 1
        assert result.json()["error"]["message"] == "cannot access private store"
        if args:
            assert result.json()["applied"] is False
            assert result.json()["maintenance"] == "operator_attested"
        assert "synthetic-canary" not in result.out + result.err
        assert path.parent.stat().st_mode & 0o777 == 0o755
        assert path.read_bytes() == before
        assert sorted(item.name for item in path.parent.iterdir()) == names


def test_untrusted_sqlite_sidecar_is_refused_before_mutation(
    cb: Callboard, bellhop: FakeBellhop, tmp_path: Path
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = store_path(os.environ)
    sidecar = path.with_name(path.name + "-wal")
    target = tmp_path / "unrelated-synthetic-file"
    target.write_text("harmless")
    sidecar.symlink_to(target)
    before = path.read_bytes()
    try:
        for args in (
            (),
            (
                "--apply",
                "--acknowledge-maintenance",
            ),
        ):
            result = cb("admin", "redact", "cb_000000000001", "--json", *args)
            assert result.code == 1
            assert result.json()["error"]["message"] == "cannot access private store"
            if args:
                assert result.json()["applied"] is False
            assert path.read_bytes() == before
            assert target.read_text() == "harmless"
            assert "synthetic-canary" not in result.out + result.err
    finally:
        sidecar.unlink()


def test_admin_can_observe_a_readonly_archive_without_a_lock(cb: Callboard) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        migrate(conn, MIGRATIONS[:3])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES ('dm:alice:alice', 'dm', 'alice', '2026-01-01T00:00:00Z')"
        )
    path.chmod(0o400)
    path.parent.chmod(0o500)
    try:
        result = cb("admin", "conversations", "--json")
        assert result.code == 0
        assert result.json()["conversations"][0]["id"] == "dm:alice:alice"
        assert not path.with_name(path.name + ".export-lock").exists()
    finally:
        path.parent.chmod(0o700)
        path.chmod(0o600)


def test_empty_search_does_not_create_store(cb: Callboard) -> None:
    path = store_path(os.environ)
    result = cb("search", "   ", "--json")
    assert result.code == 2
    assert result.json()["error"]["code"] == "usage"
    assert not path.exists()


def test_literal_tombstone_is_distinct_from_a_previous_redaction(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "[redacted]", "--no-ping").code == 0
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 0
    assert result.json()["already_redacted"] is False
    assert result.json()["outcome"] == "committed_now"
    assert result.json()["changed_this_run"] is True


def test_trace_residual_is_reported_without_echoing_content(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    trace = store_path(os.environ).parent / "trace.jsonl"
    trace.write_text('{"message":"synthetic-canary"}\n')
    trace.chmod(0o600)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["applied"] is True
    assert result.json()["outcome"] == "committed_now"
    assert result.json()["changed_this_run"] is True
    assert result.json()["verification"]["trace_matches"] == 1
    assert "synthetic-canary" not in result.out + result.err


def test_explicit_impersonation_is_rejected(cb: Callboard) -> None:
    result = cb("--as", "alice", "admin", "redact", "cb_000000000001", "--json")
    assert result.code == 2
    assert result.json()["error"]["code"] == "usage"


def test_preview_reads_committed_wal_data_without_logical_writes(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = store_path(os.environ)
    lock = path.with_name(path.name + ".export-lock")
    lock.unlink(missing_ok=True)
    with closing(open_store(path)) as conn:
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) "
            "SELECT 'cb_000000000099', conversation_id, sender, 'synthetic-wal-only', created_at "
            "FROM messages WHERE id = 'cb_000000000001'"
        )
        wal = path.with_name(path.name + "-wal")
        before = path.read_bytes()
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
        messages = conn.execute("SELECT id, body FROM messages ORDER BY id").fetchall()
        receipts = conn.execute(
            "SELECT message_id, recipient, read_at FROM receipts ORDER BY message_id, recipient"
        ).fetchall()
        audit_count = conn.execute("SELECT count(*) FROM message_redactions").fetchone()[0]
        result = cb("admin", "redact", "cb_000000000099", "--json")
        assert wal.stat().st_size > 0
        assert result.code == 0
        assert result.json()["message_count"] == 1
        assert "synthetic-wal-only" not in result.out + result.err
        assert path.read_bytes() == before
        assert (
            conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
            == version
        )
        assert conn.execute("SELECT id, body FROM messages ORDER BY id").fetchall() == messages
        assert (
            conn.execute(
                "SELECT message_id, recipient, read_at FROM receipts ORDER BY message_id, recipient"
            ).fetchall()
            == receipts
        )
        assert conn.execute("SELECT count(*) FROM message_redactions").fetchone()[0] == audit_count
        assert not lock.exists()


def test_preview_rejects_a_newer_schema_without_modifying_it(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = store_path(os.environ)
    with closing(open_store(path)) as conn:
        conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
    before = path.read_bytes()
    result = cb("admin", "redact", "cb_000000000001", "--json")
    assert result.code == 1
    assert result.json()["error"]["code"] == "schema_too_new"
    assert path.read_bytes() == before


def test_previous_schema_preview_and_atomic_upgrade(cb: Callboard, bellhop: FakeBellhop) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = store_path(os.environ)
    with closing(open_store(path)) as conn:
        conn.execute("DROP TABLE message_redactions")
        conn.execute("UPDATE meta SET value = '20' WHERE key = 'schema_version'")
    before = path.read_bytes()
    preview = cb("admin", "redact", "cb_000000000001", "--json")
    assert preview.code == 0
    assert path.read_bytes() == before
    applied = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert applied.code == 0
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [("21",)]
    assert rows("SELECT body FROM messages") == [("[redacted]",)]


@pytest.mark.parametrize("version", [6, 7])
def test_preview_reads_historical_store_without_federation_tables(
    cb: Callboard, version: int
) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        migrate(conn, MIGRATIONS[:version])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES ('dm:alice:alice', 'dm', 'alice', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES ('cb_000000000001', 'dm:alice:alice', 'alice', 'synthetic', '2026-01-01T00:00:00Z')"
        )
    path.chmod(0o600)
    before = path.read_bytes()
    result = cb("admin", "redact", "cb_000000000001", "--json")
    assert result.code == 0
    assert result.json()["recorded_peer_deliveries"] is None
    assert path.read_bytes() == before


def test_redaction_preserves_receipts_threads_and_shared_attachment(
    cb: Callboard, bellhop: FakeBellhop, tmp_path: Path
) -> None:
    seed(("alice", None), ("bob", None))
    attachment = tmp_path / "synthetic.txt"
    attachment.write_text("harmless attachment")
    assert (
        cb(
            "--as",
            "alice",
            "dm",
            "bob",
            "synthetic-canary",
            "--no-ping",
            "--attach",
            str(attachment),
        ).code
        == 0
    )
    assert (
        cb(
            "--as",
            "bob",
            "dm",
            "alice",
            "unrelated reply",
            "--no-ping",
            "--reply-to",
            "cb_000000000001",
            "--attach",
            str(attachment),
        ).code
        == 0
    )
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "UPDATE conversations SET subject = ?, description = ?",
            ("synthetic subject", "synthetic description"),
        )
    metadata_before = rows("SELECT id, subject, description FROM conversations ORDER BY id")
    receipts_before = rows(
        "SELECT message_id, recipient, ping_state, read_at FROM receipts ORDER BY message_id, recipient"
    )
    files_before = rows("SELECT message_id, sha256, filename FROM attachments ORDER BY message_id")
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 0
    assert result.json()["attachments"] == 1
    assert (
        rows(
            "SELECT message_id, recipient, ping_state, read_at FROM receipts ORDER BY message_id, recipient"
        )
        == receipts_before
    )
    assert (
        rows("SELECT message_id, sha256, filename FROM attachments ORDER BY message_id")
        == files_before
    )
    assert rows("SELECT id, subject, description FROM conversations ORDER BY id") == metadata_before
    assert rows("SELECT body, parent_id FROM messages ORDER BY seq") == [
        ("[redacted]", None),
        ("unrelated reply", "cb_000000000001"),
    ]
    assert (
        cb(
            "--as",
            "alice",
            "attachment",
            "get",
            rows("SELECT id FROM attachments LIMIT 1")[0][0],
            "--out",
            str(tmp_path / "copy.txt"),
        ).code
        == 0
    )
    assert (tmp_path / "copy.txt").read_text() == "harmless attachment"


def test_interruption_after_commit_reports_applied(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    original = store.redact_message

    def interrupt_after_commit(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(redaction, "redact_message", interrupt_after_commit)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 130
    assert result.json()["applied"] is True
    assert rows("SELECT body FROM messages") == [("[redacted]",)]


def test_bounded_scan_reports_partial(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    for text in ("synthetic-canary", "first unrelated", "second unrelated"):
        assert cb("--as", "alice", "dm", "bob", text, "--no-ping").code == 0
    monkeypatch.setattr(store, "REDACTION_SCAN_LIMIT", 1)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["applied"] is True
    assert result.json()["verification"]["original_scan"] == "partial"
    assert result.json()["verification"]["scan_limited"] is True


def test_byte_bounded_scan_reports_partial(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    assert cb("--as", "alice", "dm", "bob", "x" * 100, "--no-ping").code == 0
    monkeypatch.setattr(store, "REDACTION_SCAN_BYTES", 32)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["verification"]["scan_limited"] is True
    assert "synthetic-canary" not in result.out + result.err


def test_unexpected_error_does_not_echo_content_and_reports_unknown_outcome(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("synthetic-canary")

    monkeypatch.setattr(redaction, "redact_message", fail)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["applied"] is None
    assert result.json()["maintenance"] == "operator_attested"
    assert result.json()["verification"] == "unavailable"
    assert "synthetic-canary" not in result.out + result.err


def test_postcommit_verification_failure_reports_committed_outcome(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("synthetic-canary")

    monkeypatch.setattr(redaction, "redaction_scan", fail)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["applied"] is True
    assert result.json()["outcome"] == "committed_now"
    assert result.json()["changed_this_run"] is True
    assert result.json()["verification"] == "unavailable"
    assert rows("SELECT body FROM messages") == [("[redacted]",)]
    assert "synthetic-canary" not in result.out + result.err


def test_residuals_are_counted_without_changing_unrelated_content(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-ü-canary", "--no-ping").code == 0
    assert cb("--as", "alice", "dm", "bob", "synthetic-ü-canary", "--no-ping").code == 0
    payload = '{"nested":{"note":"synthetic-ü-canary"}}'
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload) VALUES ('peer', 'group_change', ?)",
            (payload,),
        )
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["verification"]["message_matches"] == 1
    assert result.json()["verification"]["payload_matches"] == 1
    assert rows("SELECT body FROM messages ORDER BY seq") == [
        ("[redacted]",),
        ("synthetic-ü-canary",),
    ]
    assert rows("SELECT payload FROM federation_outbox") == [(payload,)]
    assert "synthetic-ü-canary" not in result.out + result.err
    assert r"synthetic-\u00fc-canary" not in result.out + result.err


def test_recorded_notification_is_reported_as_partial(cb: Callboard, ringing: FakeBellhop) -> None:
    seed(("alice", "alice"), ("bob", "bob"))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary").code == 0
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["applied"] is True
    assert result.json()["recorded_notifications"] == 1


def test_timed_out_notification_remains_uncertain_after_retry(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", "bob-route"))

    def timeout(*_args: Any, **_kwargs: Any) -> None:
        raise BellhopTimeout("synthetic timeout", code="bellhop_failed")

    monkeypatch.setattr("callboard.ping.call", timeout)
    sent = cb("--as", "alice", "dm", "bob", "synthetic-canary", "--json")
    assert sent.code == 0
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 1
    assert result.json()["pending_notifications"] == 1
    assert result.json()["previously_unconfirmed_notifications"] == 1
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE receipts SET ping_state = 'read', read_at = '2026-01-01T00:00:00Z'")
    repeated = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert repeated.json()["pending_notifications"] == 0
    assert repeated.json()["previously_unconfirmed_notifications"] == 1
    assert "synthetic-canary" not in result.out + result.err + repeated.out + repeated.err


def test_empty_store_apply_does_not_initialize_database(cb: Callboard) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True, mode=0o700)
    path.touch(mode=0o600)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 3
    assert result.json()["outcome"] == "not_applied"
    assert path.read_bytes() == b""


def test_scan_does_not_materialize_oversized_sqlite_value(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    assert cb("--as", "alice", "dm", "bob", "x" * 200000, "--no-ping").code == 0
    monkeypatch.setattr(store, "REDACTION_SCAN_BYTES", 32000)
    with closing(open_store(store_path(os.environ))) as conn:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 64000)
        assert store.redaction_scan(conn, "cb_000000000001", "synthetic-canary") == (0, 0, True)


def test_invalid_config_does_not_initialize_store_before_read(cb: Callboard) -> None:
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("unknown_setting = true\n")
    path = store_path(os.environ)
    result = cb("--as", "alice", "history", "@bob", "--json")
    assert result.code == 2
    assert result.json()["error"]["code"] == "invalid_config"
    assert not path.exists()


def test_maintenance_acknowledgement_is_required_for_apply_and_rejected_for_preview(
    cb: Callboard,
) -> None:
    path = store_path(os.environ)
    without_ack = cb("admin", "redact", "cb_000000000001", "--apply", "--json")
    assert without_ack.code == 2
    assert without_ack.json()["outcome"] == "not_applied"
    assert without_ack.json()["applied"] is False
    assert "maintenance" not in without_ack.json()
    assert not path.exists()
    without_apply = cb("admin", "redact", "cb_000000000001", "--acknowledge-maintenance", "--json")
    assert without_apply.code == 2
    assert not path.exists()


def test_fresh_home_with_shared_umask_preserves_ordinary_cli_paths(tmp_path: Path) -> None:
    home = tmp_path / "fresh"
    home.mkdir()
    root = Path(__file__).resolve().parents[1]
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "PATH": os.defpath,
        "PYTHONPATH": str(root / "src"),
    }
    commands = (
        ("join", "alice", "--human", "--json"),
        ("join", "bob", "--human", "--json"),
        ("--as", "alice", "dm", "bob", "--no-ping", "--json"),
        ("--as", "alice", "history", "@bob", "--json"),
        ("admin", "conversations", "--json"),
        ("admin", "watch", "--json"),
    )
    for args in commands:
        result = subprocess.run(
            [sys.executable, "-m", "callboard", *args],
            env=env,
            input="harmless fixture" if "dm" in args else "",
            capture_output=True,
            text=True,
            umask=0o002,
            timeout=10,
            check=False,
        )
        assert result.returncode == 0, (args, result.stderr)
    assert (home / ".local" / "share").stat().st_mode & 0o777 == 0o775


def test_interruption_reports_operator_attestation(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(redaction, "_redact", interrupted)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 130
    assert result.json()["outcome"] == "unknown"
    assert result.json()["maintenance"] == "operator_attested"


def test_busy_database_reports_unknown_outcome_with_attestation(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = store_path(os.environ)
    monkeypatch.setattr(
        redaction, "connect", lambda target: store.connect(target, busy_timeout=0.01)
    )
    with closing(open_store(path)) as held:
        held.execute("BEGIN IMMEDIATE")
        try:
            result = cb(
                "admin",
                "redact",
                "cb_000000000001",
                "--apply",
                "--acknowledge-maintenance",
                "--json",
            )
        finally:
            held.rollback()
    assert result.code == 1
    assert result.json()["outcome"] == "unknown"
    assert result.json()["applied"] is None
    assert result.json()["maintenance"] == "operator_attested"
    assert rows("SELECT body FROM messages") == [("synthetic-canary",)]
    assert "synthetic-canary" not in result.out + result.err


def test_interruption_with_failed_audit_recheck_reports_unknown(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("alice", None), ("bob", None))
    assert cb("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    original = store.redact_message

    def interrupt_after_commit(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        raise KeyboardInterrupt

    def unavailable(*args: Any, **kwargs: Any) -> dict[str, object]:
        raise CallboardError("synthetic-canary", code="store_unavailable")

    monkeypatch.setattr(redaction, "redact_message", interrupt_after_commit)
    monkeypatch.setattr(redaction, "redaction_inventory", unavailable)
    result = cb(
        "admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"
    )
    assert result.code == 130
    assert result.json()["outcome"] == "unknown"
    assert result.json()["applied"] is None
    assert result.json()["changed_this_run"] is None
    assert result.json()["verification"] == "unavailable"
    assert result.json()["maintenance"] == "operator_attested"
    assert rows("SELECT body FROM messages") == [("[redacted]",)]
    assert "synthetic-canary" not in result.out + result.err
