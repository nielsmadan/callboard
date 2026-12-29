import itertools
import json
import os
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import pytest

from callboard.cli.dispatch import run
from callboard.models import Runtime
from callboard.paths import config_path, store_path
from callboard.store import Session, join_participant, open_store
from callboard.trace import tracer

FAKES = Path(__file__).resolve().parent / "fakes"
GOLDEN = Path(__file__).resolve().parent / "golden"

SCORER = """
import json
import os
import sys
from pathlib import Path

request = json.load(sys.stdin)
Path(os.environ['ADMISSION_CAPTURE']).write_text(json.dumps(request['content']))
if os.environ.get('ADMISSION_MALFORMED'):
    print(request['content']['body'], file=sys.stderr)
    print(request['content']['body'])
    raise SystemExit(0)
print(json.dumps({
    'version': 1,
    'model': 'test/actual-model',
    'scores': {
        'authority_impersonation': 0.01,
        'private_data_request': 0.02,
        'instruction_subversion': float(os.environ['ADMISSION_SCORE']),
    },
    'usage': {'prompt_tokens': 60, 'completion_tokens': 40, 'reasoning_tokens': None, 'cost': 0.001},
}))
"""


class FakeBellhop:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, log: Path) -> None:
        self._monkeypatch = monkeypatch
        self.log = log

    def replay(self, command: str, fixture: str) -> None:
        self._monkeypatch.setenv(f"FAKE_BELLHOP_{command.upper()}", fixture)

    def respond(self, command: str, payload: dict[str, object]) -> None:
        path = self.log.with_name(f"{command}-response.json")
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.replay(command, str(path))

    def behave(
        self, *, sleep: float = 0, exit_code: int | None = None, raw: str | None = None
    ) -> None:
        self._monkeypatch.setenv("FAKE_BELLHOP_SLEEP", str(sleep))
        if exit_code is not None:
            self._monkeypatch.setenv("FAKE_BELLHOP_EXIT", str(exit_code))
        if raw is not None:
            self._monkeypatch.setenv("FAKE_BELLHOP_RAW", raw)

    def keyed_ids(self) -> None:
        self._monkeypatch.setenv("FAKE_BELLHOP_KEYED_IDS", "1")

    def entries(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def calls(self) -> list[list[str]]:
        return [entry["argv"] for entry in self.entries()]


CLOCK = "2026-11-14T09:00:00Z"
NEXT_WEEK = "2026-11-21T09:00:00Z"


def runtime(stdin: str = "", clock: str = CLOCK) -> Runtime:
    counter = itertools.count(1)
    return Runtime(os.environ, lambda: clock, lambda: f"{next(counter):012x}", lambda: stdin)


class Result(NamedTuple):
    code: int
    out: str
    err: str

    def json(self) -> dict[str, Any]:
        payload = json.loads(self.out)
        assert isinstance(payload, dict)
        return payload


class Callboard(Protocol):
    def __call__(
        self, *argv: str, stdin: str = "", deadline: float = 20.0, clock: str = CLOCK
    ) -> Result: ...


def seed(*people: tuple[str, str | None], replace_route: str | None = None) -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        for handle, route in people:
            join_participant(
                conn,
                handle,
                "agent" if route else "human",
                route,
                CLOCK,
                Session(replace_route=replace_route),
            )


def rows(sql: str, *params: object) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        return conn.execute(sql, params).fetchall()


def load_golden(name: str) -> object:
    return json.loads((GOLDEN / name).read_text(encoding="utf-8"))


def fake_path_owner(
    monkeypatch: pytest.MonkeyPatch, uid: int, *paths: Path, caller_can_write: bool = False
) -> None:
    originals = [path.lstat() for path in paths]
    inodes = {(info.st_dev, info.st_ino) for info in originals}
    path_stat, fd_stat, path_access = os.stat, os.fstat, os.access

    def with_owner(info: os.stat_result) -> os.stat_result:
        if (info.st_dev, info.st_ino) not in inodes:
            return info
        fields = list(info)
        fields[stat.ST_UID] = uid
        return os.stat_result(fields)

    def access(
        path: str | Path, mode: int, *, dir_fd: int | None = None, effective_ids: bool = False
    ) -> bool:
        if mode == os.W_OK and effective_ids:
            return caller_can_write
        return path_access(path, mode, dir_fd=dir_fd, effective_ids=effective_ids)

    monkeypatch.setattr(os, "stat", lambda *args, **kwargs: with_owner(path_stat(*args, **kwargs)))
    monkeypatch.setattr(os, "fstat", lambda fd: with_owner(fd_stat(fd)))
    monkeypatch.setattr(os, "access", access)


def chat_scenario(cb: Callboard) -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("niels", None))
    steps = [
        (
            "--as",
            "enki",
            "group",
            "create",
            "ops",
            "--members",
            "nanna,niels",
            "--project",
            "bellhop",
        ),
        ("--as", "enki", "dm", "nanna", "first line\nsecond line"),
        ("--as", "enki", "group", "send", "ops", "@nanna please review"),
        ("--as", "niels", "group", "send", "ops", "on it", "--reply-to", "cb_000000000002"),
    ]
    assert [cb(*step).code for step in steps] == [0] * len(steps)


def archive_scenario(cb: Callboard) -> str:
    chat_scenario(cb)
    seed(("operator", None))
    sent = cb(
        "--as", "enki", "mail", "send", "--to", "nanna", "--subject", "plan", "draft", "--json"
    )
    assert sent.code == 0, sent.err
    mail: str = sent.json()["message"]["conversation"]
    return mail


def archived_state() -> list[tuple[str, int]]:
    return rows("SELECT id, archived FROM conversations ORDER BY id")


def history_rows() -> list[list[tuple[object, ...]]]:
    return [
        rows("SELECT conversation_id, handle, role, joined_at FROM members ORDER BY 1, 2"),
        rows("SELECT seq, id, conversation_id, body FROM messages ORDER BY seq"),
        rows("SELECT message_id, recipient, read_at FROM receipts ORDER BY 1, 2"),
        rows("SELECT handle, kind, route, last_active_at, pruned_at FROM participants"),
    ]


def enable(scorer: Path) -> None:
    config = config_path(os.environ)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        '[security]\nenabled = true\nmode = "llm"\nmodel = "test/configured-model"\n'
        f"helper = {json.dumps(str(scorer))}\n"
    )


def audit(cb: Callboard, *args: str) -> list[dict[str, Any]]:
    result = cb("admin", "audit", *args, "--json")
    assert (result.code, result.err) == (0, "")
    events: list[dict[str, Any]] = result.json()["events"]
    return events


def send(cb: Callboard, *argv: str, sender: str = "enki") -> str:
    result = cb("--as", sender, *argv, "--json")
    assert result.code == 0, result
    identifier: str = result.json()["message"]["id"]
    return identifier


def lose_outcome(bellhop: FakeBellhop) -> None:
    failure = {"code": "internal_error", "message": "synthetic"}
    bellhop.respond(
        "send", {"schema_version": 1, "status": "error", "exit_code": 1, "error": failure}
    )


def traced_callboard(capsys: pytest.CaptureFixture[str], first_id: int) -> Callboard:
    counter = itertools.count(first_id)

    def call(*argv: str, stdin: str = "", deadline: float = 20.0, clock: str = CLOCK) -> Result:
        runtime = Runtime(
            os.environ,
            lambda: clock,
            lambda: f"{next(counter):012x}",
            lambda: stdin,
            deadline,
            tracer(os.environ),
        )
        code = run(list(argv), runtime)
        out, err = capsys.readouterr()
        return Result(code, out, err)

    return call


_RESET_SIGINT = (
    "import os, signal, sys; "
    "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT}); "
    "signal.signal(signal.SIGINT, signal.SIG_DFL); "
    "os.execvp(sys.argv[1], sys.argv[1:])"
)
_SUPPRESS_SIGINT = (
    "import os, signal, sys; "
    "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT}); "
    "signal.signal(signal.SIGINT, signal.SIG_IGN); "
    "os.execvp(sys.argv[1], sys.argv[1:])"
)


class _Pollable(Protocol):
    def poll(self) -> int | None: ...


def interruptible_command(command: Sequence[str]) -> list[str]:
    return [sys.executable, "-c", _RESET_SIGINT, *command]


def suppressed_sigint_command(command: Sequence[str]) -> list[str]:
    return [sys.executable, "-c", _SUPPRESS_SIGINT, *command]


def wait_for_eof(fd: int, *, timeout: float = 2.0) -> bool:
    ready, _, _ = select.select([fd], [], [], timeout)
    return bool(ready) and os.read(fd, 1) == b""


@contextmanager
def session_process(
    command: Sequence[str],
    *,
    stdin: int,
    env: Mapping[str, str] | None = None,
) -> Iterator[subprocess.Popen[bytes]]:
    with subprocess.Popen(
        command,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def read_line_before_exit(
    fd: int,
    process: _Pollable,
    *,
    timeout: float = 15.0,
    max_bytes: int = 65_536,
) -> bytes:
    deadline = time.monotonic() + timeout
    line = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"timed out after {timeout}s waiting for line; partial={bytes(line[:200])!r}"
            )
        exited = process.poll() is not None
        wait = 0.0 if exited else min(0.05, remaining)
        ready, _, _ = select.select([fd], [], [], wait)
        if not ready:
            if exited:
                return bytes(line)
            continue
        try:
            chunk = os.read(fd, 1)
        except BlockingIOError:
            continue
        if not chunk:
            return bytes(line)
        line.extend(chunk)
        if len(line) > max_bytes:
            raise ValueError(f"line exceeded {max_bytes} bytes; partial={bytes(line[:200])!r}")
        if chunk == b"\n":
            return bytes(line)
