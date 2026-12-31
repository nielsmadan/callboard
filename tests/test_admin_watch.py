import io
import itertools
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from callboard import observe
from callboard.cli import admin
from callboard.cli.admin import (
    Seams,
    file_identity,
    json_formats,
    open_watched,
    print_line,
    stdin_wait,
    stream,
    text_formats,
)
from callboard.conversations import ensure_dm
from callboard.errors import CallboardError
from callboard.federation import queue_direct, receive_direct
from callboard.federation_store import next_work, settle_work
from callboard.federation_wire import Direct, Origin
from callboard.models import ADMIN_BODY_LIMIT, Batch, Message
from callboard.observe import MAX_BATCH, MAX_BODY_BYTES, FeedRevision, batch, fingerprint
from callboard.paths import attachments_dir, store_path
from callboard.store import (
    MIGRATIONS,
    connect,
    join_participant,
    migrate,
    open_readonly,
    open_store,
    pin_machine,
)
from helpers import CLOCK, Callboard, FakeBellhop, chat_scenario, load_golden, seed

type Step = Callable[[], None]
type Opener = Callable[[Path], sqlite3.Connection | None]


@pytest.fixture
def scenario(cb: Callboard, ringing: FakeBellhop) -> None:
    chat_scenario(cb)


def store() -> Path:
    return store_path(os.environ)


@contextmanager
def opened() -> Iterator[sqlite3.Connection]:
    conn = open_readonly(store())
    assert conn is not None
    with closing(conn):
        yield conn


def ok(cb: Callboard, *argv: str) -> Step:
    def step() -> None:
        result = cb(*argv)
        assert result.code == 0, result.err

    return step


def insert(conversation_id: str, sender: str, bodies: list[str]) -> None:
    with closing(sqlite3.connect(store())) as conn, conn:
        start = int(conn.execute("SELECT coalesce(max(seq), 0) FROM messages").fetchone()[0])
        conn.executemany(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                (f"cb_bulk{start + index:08d}", conversation_id, sender, body, CLOCK)
                for index, body in enumerate(bodies, start=1)
            ],
        )


class Script:
    def __init__(self, *steps: Step) -> None:
        self.steps = list(steps)
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> bool:
        self.waits.append(seconds)
        if seconds == 0:
            return True
        if not self.steps:
            return False
        self.steps.pop(0)()
        return True


def watched(
    *steps: Step,
    open_store: Opener = open_watched,
    clock: Callable[[], float] = time.monotonic,
    chats_only: bool = False,
) -> tuple[list[dict[str, Any]], Script]:
    script = Script(*steps)
    lines: list[str] = []
    seams = Seams(script, lines.append, file_identity, open_store, clock)
    formats = json_formats(store(), attachments_dir(os.environ))
    assert stream(store(), 0.25, formats, seams, chats_only=chats_only) == 0
    return [json.loads(line) for line in lines], script


def summary(event: dict[str, Any], conversation_id: str) -> dict[str, Any]:
    found: dict[str, Any] = next(
        item for item in event["conversations"] if item["id"] == conversation_id
    )
    return found


def seqs(events: list[dict[str, Any]]) -> list[list[int]]:
    return [
        [item["seq"] for item in event["messages"]]
        for event in events
        if event["event"] == "messages"
    ]


def busy_error(code: int = sqlite3.SQLITE_BUSY) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code
    return error


def busy_store(failures: int, code: int = sqlite3.SQLITE_BUSY) -> Opener:
    remaining = [failures]

    class Busy(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql == "BEGIN" and remaining[0] > 0:
                remaining[0] -= 1
                raise busy_error(code)
            return super().execute(sql, parameters)

    def open_store(path: Path) -> sqlite3.Connection:
        uri = path.absolute().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, factory=Busy)
        conn.row_factory = sqlite3.Row
        return conn

    return open_store


@pytest.mark.usefixtures("scenario")
def test_batch_returns_new_messages_with_their_conversations_after_the_batch() -> None:
    with opened() as conn:
        found, _ = batch(conn, 1)
    assert [(item.seq, item.message.body) for item in found.messages] == [
        (2, "@nanna please review"),
        (3, "on it"),
    ]
    assert [(item.conversation.id, item.messages, item.first_seq) for item in found.touched] == [
        ("group:ops", 2, 2)
    ]
    assert (found.cursor, found.full) == (3, False)


@pytest.mark.usefixtures("scenario")
def test_batch_stops_at_the_message_cap() -> None:
    insert("group:ops", "enki", [f"bulk {index}" for index in range(MAX_BATCH + 50)])
    with opened() as conn:
        first, _ = batch(conn, 3)
        rest, _ = batch(conn, first.cursor)
    assert (len(first.messages), first.cursor, first.full) == (MAX_BATCH, 3 + MAX_BATCH, True)
    assert first.touched[0].messages == 2 + MAX_BATCH
    assert first.touched[0].last is not None
    assert first.touched[0].last.seq == first.cursor
    assert (len(rest.messages), rest.full) == (50, False)
    assert rest.touched[0].messages == 2 + MAX_BATCH + 50


@pytest.mark.usefixtures("scenario")
def test_batch_cap_counts_the_bodies_as_emitted_after_the_cut() -> None:
    per_body = ADMIN_BODY_LIMIT + 2
    fits = MAX_BODY_BYTES // per_body
    insert("group:ops", "enki", ["a" * (ADMIN_BODY_LIMIT * 16)] * (fits + 1))
    with opened() as conn:
        first, _ = batch(conn, 3)
        rest, _ = batch(conn, first.cursor)
    assert (len(first.messages), first.full) == (fits, True)
    assert (len(rest.messages), rest.full) == (1, False)


@pytest.mark.usefixtures("scenario")
def test_the_body_cap_counts_escaped_bytes() -> None:
    escaped = "\x01" * ADMIN_BODY_LIMIT
    fits = MAX_BODY_BYTES // (6 * ADMIN_BODY_LIMIT + 2)
    insert("group:ops", "enki", [escaped] * (fits + 1))
    with opened() as conn:
        first, _ = batch(conn, 3)
        rest, _ = batch(conn, first.cursor)
    assert (len(first.messages), first.full) == (fits, True)
    assert (len(rest.messages), rest.full) == (1, False)


def fingerprint_now() -> str:
    with opened() as conn:
        return fingerprint(conn)


@pytest.mark.usefixtures("ringing")
def test_the_fingerprint_follows_conversations_and_members(cb: Callboard) -> None:
    seed(("enki", None), ("nanna", None), ("utu", None), ("an", None))
    changes = [
        ("--as", "enki", "group", "create", "ops", "--members", "nanna"),
        ("--as", "enki", "dm", "nanna", "hello"),
        ("--as", "enki", "group", "add", "ops", "utu"),
        ("--as", "enki", "group", "remove", "ops", "nanna"),
    ]
    prints = [fingerprint_now()]
    for change in changes:
        ok(cb, *change)()
        prints.append(fingerprint_now())
    assert len(set(prints)) == len(prints)


@pytest.mark.usefixtures("ringing")
def test_the_fingerprint_sees_a_member_swap_that_reuses_the_rowid(cb: Callboard) -> None:
    seed(("enki", None), ("nanna", None), ("utu", None), ("an", None))
    ok(cb, "--as", "enki", "group", "create", "ops", "--members", "nanna,utu")()
    before = fingerprint_now()
    rowid = "SELECT count(*), max(rowid) FROM members"
    with closing(sqlite3.connect(store())) as conn:
        counted = conn.execute(rowid).fetchone()
    ok(cb, "--as", "enki", "group", "remove", "ops", "utu")()
    ok(cb, "--as", "enki", "group", "add", "ops", "an")()
    with closing(sqlite3.connect(store())) as conn:
        assert conn.execute(rowid).fetchone() == counted
    assert fingerprint_now() != before


@pytest.mark.usefixtures("scenario")
def test_the_fingerprint_stays_after_a_plain_send(cb: Callboard) -> None:
    before = fingerprint_now()
    ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm")()
    assert fingerprint_now() == before


def test_batch_checks_historical_visibility_without_scanning_relay_history(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:11])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at, peer)"
            " VALUES ('enki', 'human', ?, NULL), ('studio/alex', 'human', ?, 'studio')",
            (CLOCK, CLOCK),
        )
        for name in ("admitted", "relay"):
            conversation = f"group:{name}"
            conn.execute(
                "INSERT INTO conversations (id, kind, created_by, created_at)"
                " VALUES (?, 'group', 'studio/alex', ?)",
                (conversation, CLOCK),
            )
            conn.execute(
                "INSERT INTO group_instances"
                " (id, conversation_id, home, name, version, shared, remote_open)"
                " VALUES (?, ?, 'studio', ?, 1, 1, 0)",
                (name, conversation, name),
            )
        conn.execute(
            """WITH RECURSIVE posts(seq) AS (VALUES(1) UNION ALL SELECT seq + 1 FROM posts WHERE seq < 2000)
               INSERT INTO messages (id, conversation_id, sender, body, created_at)
               SELECT 'post-' || seq, CASE seq WHEN 1 THEN 'group:admitted' ELSE 'group:relay' END,
                      'studio/alex', 'hello', ? FROM posts""",
            (CLOCK,),
        )
        conn.execute(
            """INSERT INTO group_posts (message_id, instance_id, position)
               SELECT id, substr(conversation_id, 7), seq FROM messages"""
        )
        conn.execute("INSERT INTO group_audience SELECT id, 'studio/alex', 1 FROM messages")
        conn.execute("INSERT INTO group_audience VALUES ('post-1', 'enki', 1)")
        legacy = observe.snapshot(conn)
        migrate(conn)
        current = observe.snapshot(conn)
        assert current.conversations == legacy.conversations
        assert [item.conversation.id for item in current.conversations] == ["group:admitted"]

        ticks = itertools.count()
        conn.set_progress_handler(lambda: next(ticks) and 0, 100)
        result, _ = batch(conn, current.cursor)
        conn.set_progress_handler(None, 0)
        assert (result.scanned, result.messages) == (2000, ())
        assert next(ticks) < 50


@pytest.mark.usefixtures("scenario")
def test_watch_starts_with_a_snapshot_and_exits_on_eof() -> None:
    events, script = watched()
    assert [(event["event"], event["cursor"]) for event in events] == [("snapshot", 3)]
    assert events[0]["store"] == str(store())
    assert [item["id"] for item in events[0]["conversations"]] == ["group:ops", "dm:enki:nanna"]
    assert script.waits == [0.25]


@pytest.mark.usefixtures("scenario")
def test_messages_committed_between_waits_arrive_once(cb: Callboard) -> None:
    def two() -> None:
        ok(cb, "--as", "nanna", "dm", "enki", "merged")()
        ok(cb, "--as", "enki", "group", "send", "ops", "thanks")()

    events, _ = watched(
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"), lambda: None, two, lambda: None
    )
    assert [event["event"] for event in events] == ["snapshot", "messages", "messages"]
    assert seqs(events) == [[4], [5, 6]]
    assert events[2]["cursor"] == 6
    assert [item["id"] for item in events[2]["conversations"]] == ["group:ops", "dm:enki:nanna"]
    assert summary(events[2], "group:ops")["last"]["preview"] == "thanks"
    assert events[1]["messages"][0]["body_truncated"] is False


@pytest.mark.usefixtures("scenario")
def test_watch_lines_match_the_goldens(cb: Callboard) -> None:
    reply = ("--as", "nanna", "group", "send", "ops", "lgtm", "--reply-to", "cb_000000000003")
    events, _ = watched(ok(cb, *reply))
    snapshot = load_golden("admin-watch-snapshot.json")
    assert isinstance(snapshot, dict)
    identity = file_identity(store())
    assert identity is not None
    assert events == [
        {**snapshot, "store": str(store()), "store_identity": f"{identity[0]}:{identity[1]}"},
        load_golden("admin-watch-messages.json"),
    ]


def settle_studio_delivery() -> None:
    with closing(open_store(store())) as conn:
        work = next_work(conn, "studio", ())
        assert work is not None
        assert settle_work(conn, work)


def test_watch_emits_delivery_changes_with_the_same_message_cursor(cb: Callboard) -> None:
    seed(("enki", None))
    first, second = "cb_000000000001", "cb_000000000002"
    conversation = "dm:enki:studio/alex"
    with closing(open_store(store())) as conn:
        pin_machine(conn, "laptop")
        incoming = Direct(
            Origin("studio", "1" * 32),
            "studio/alex",
            "laptop/enki",
            "human",
            "I can reproduce it here",
            None,
            CLOCK,
            "none",
        )
        receive_direct(conn, incoming, first)
        draft = Message(second, conversation, "enki", "Thanks, I have the logs", first, CLOCK)
        queue_direct(conn, "laptop", draft, "studio/alex", ping="none")

    def mark_read() -> None:
        assert cb("--as", "enki", "read", first).code == 0

    initial, _ = watched()
    assert summary(initial[0], conversation)["last"]["deliveries"] == [
        {"recipient": "studio/alex", "delivery": {"state": "queued", "error": None}},
    ]
    events, _ = watched(settle_studio_delivery, mark_read)
    assert events == [*initial, load_golden("admin-watch-status.json")]
    history = cb("admin", "history", conversation, "--json").json()
    assert {**history, "store": "/home/u/.local/share/callboard/callboard.sqlite"} == load_golden(
        "admin-federated-history.json"
    )
    restarted, _ = watched()
    updated = summary(restarted[0], conversation)
    assert (restarted[0]["cursor"], updated["messages"], updated["last"]) == (
        2,
        2,
        history["conversation"]["last"],
    )


def test_watch_keeps_a_delivery_settled_between_message_and_status_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed(("enki", None))
    first, second = "cb_000000000001", "cb_000000000002"
    conversation = "dm:enki:studio/alex"
    with closing(open_store(store())) as conn:
        pin_machine(conn, "laptop")
        incoming = Direct(
            Origin("studio", "1" * 32),
            "studio/alex",
            "laptop/enki",
            "human",
            "First message",
            None,
            CLOCK,
            "none",
        )
        receive_direct(conn, incoming, first)

    def send() -> None:
        with closing(open_store(store())) as conn:
            draft = Message(second, conversation, "enki", "Reply", first, CLOCK)
            queue_direct(conn, "laptop", draft, "studio/alex", ping="none")

    def batch_then_settle(
        conn: sqlite3.Connection, cursor: int, **options: Any
    ) -> tuple[Batch, FeedRevision]:
        result = batch(conn, cursor, **options)
        if result[0].messages:
            settle_studio_delivery()
        return result

    monkeypatch.setattr(admin, "batch", batch_then_settle)
    events, _ = watched(send, lambda: None)
    assert [(event["event"], event["cursor"]) for event in events] == [
        ("snapshot", 1),
        ("messages", 2),
        ("message_status", 2),
    ]
    (sent,) = events[1]["messages"]
    (settled,) = events[2]["updates"]
    assert (sent["id"], sent["deliveries"]) == (
        second,
        [{"recipient": "studio/alex", "delivery": {"state": "queued", "error": None}}],
    )
    assert (settled["id"], settled["deliveries"]) == (
        second,
        [{"recipient": "studio/alex", "delivery": {"state": "received", "error": None}}],
    )
    assert sent["status_revision"] < settled["status_revision"]


@pytest.mark.usefixtures("scenario")
def test_an_archive_only_event_matches_the_golden(cb: Callboard) -> None:
    events, _ = watched(archiving(cb, "archive", "group:ops"))
    assert events[1] == load_golden("admin-watch-archive.json")


@pytest.mark.usefixtures("scenario")
def test_a_membership_change_emits_a_snapshot(cb: Callboard) -> None:
    seed(("utu", None))
    events, _ = watched(ok(cb, "--as", "enki", "group", "add", "ops", "utu"))
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    assert summary(events[1], "group:ops")["members"] == ["enki", "nanna", "niels", "utu"]
    assert events[0]["store_identity"] == events[1]["store_identity"]


@pytest.mark.usefixtures("scenario")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param("UPDATE conversations SET open = 1", (True, False), id="local"),
        pytest.param("UPDATE group_instances SET remote_open = 1", (False, True), id="paired"),
    ],
)
@pytest.mark.parametrize("chats_only", [False, True], ids=["everything", "chats-only"])
def test_a_joining_change_emits_a_snapshot_and_reaches_message_lines(
    cb: Callboard, change: str, expected: tuple[bool, bool], chats_only: bool
) -> None:
    def execute(statement: str) -> None:
        with closing(sqlite3.connect(store())) as conn, conn:
            conn.execute(statement)

    execute(
        "INSERT INTO group_instances (id, conversation_id, home, name, version, shared, remote_open)"
        " VALUES ('instance', 'group:ops', 'laptop', 'ops', 1, 1, 0)"
    )
    events, _ = watched(
        lambda: execute(change),
        ok(cb, "--as", "nanna", "dm", "enki", "hi"),
        lambda: None,
        chats_only=chats_only,
    )
    archived, _ = watched(archiving(cb, "archive", "group:ops"), chats_only=chats_only)
    assert [event["event"] for event in events] == ["snapshot", "snapshot", "messages"]
    assert [
        (found["open"], found["remote_open"])
        for found in (summary(events[0], "group:ops"), summary(events[1], "group:ops"))
    ] == [(False, False), expected]
    changed = summary(archived[1], "group:ops")
    assert (archived[1]["event"], changed["open"], changed["remote_open"]) == (
        "messages",
        *expected,
    )


@pytest.mark.usefixtures("ringing")
def test_a_missing_store_streams_once_it_is_created(cb: Callboard) -> None:
    def empty_file() -> None:
        store().parent.mkdir(parents=True)
        store().touch()

    events, _ = watched(lambda: None, empty_file, lambda: None, lambda: chat_scenario(cb))
    assert [(event["event"], event["cursor"]) for event in events] == [
        ("snapshot", 0),
        ("snapshot", 3),
    ]
    assert events[0]["conversations"] == []
    assert len(events[1]["conversations"]) == 2


def remove_store() -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{store()}{suffix}").unlink(missing_ok=True)


@pytest.mark.usefixtures("scenario")
def test_a_replaced_store_emits_a_fresh_snapshot(cb: Callboard) -> None:
    def replace() -> None:
        remove_store()
        seed(("enki", None), ("utu", None))
        ok(cb, "--as", "enki", "group", "create", "fresh", "--members", "utu")()

    events, _ = watched(replace, remove_store, lambda: None)
    assert [(event["event"], event["cursor"]) for event in events] == [
        ("snapshot", 3),
        ("snapshot", 0),
        ("snapshot", 0),
    ]
    assert [item["id"] for item in events[1]["conversations"]] == ["group:fresh"]
    assert events[2]["conversations"] == []
    assert events[2]["store_identity"] is None


@pytest.mark.usefixtures("scenario")
def test_an_atomic_store_replacement_changes_identity_at_equal_cursors() -> None:
    replacement = store().with_name("replacement.sqlite")
    with opened() as original, closing(sqlite3.connect(replacement)) as copy:
        original.backup(copy)

    def replace() -> None:
        replacement.replace(store())

    events, _ = watched(replace)
    assert [(event["event"], event["cursor"], event["status_cursor"]) for event in events] == [
        ("snapshot", 3, 0),
        ("snapshot", 3, 0),
    ]
    assert events[0]["store"] == events[1]["store"]
    assert events[0]["store_identity"] != events[1]["store_identity"]


@pytest.mark.usefixtures("scenario")
@pytest.mark.parametrize(
    "code",
    [
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_BUSY_RECOVERY,
        sqlite3.SQLITE_BUSY_SNAPSHOT,
    ],
)
def test_a_busy_store_is_retried(cb: Callboard, code: int) -> None:
    nothing: Step = lambda: None  # noqa: E731
    events, script = watched(
        *[nothing] * 3,
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"),
        open_store=busy_store(3, code),
    )
    assert [event["event"] for event in events] == ["snapshot", "messages"]
    assert seqs(events) == [[4]]
    assert len(script.waits) == 5


@pytest.mark.usefixtures("scenario")
def test_a_busy_open_is_retried() -> None:
    attempts = [0]

    def open_store(path: Path) -> sqlite3.Connection | None:
        attempts[0] += 1
        if attempts[0] == 1:
            raise CallboardError("cannot read store", code="store_unavailable") from busy_error()
        return open_watched(path)

    events, _ = watched(lambda: None, open_store=open_store)
    assert [event["event"] for event in events] == ["snapshot"]
    assert attempts == [2]


@pytest.mark.usefixtures("scenario")
def test_a_store_busy_for_thirty_seconds_fails() -> None:
    ticks = itertools.count(0, 10)
    with pytest.raises(CallboardError, match="stayed busy for 30 seconds") as raised:
        watched(*[lambda: None] * 10, open_store=busy_store(100), clock=lambda: next(ticks))
    assert raised.value.code == "store_unavailable"


@pytest.mark.usefixtures("scenario")
def test_other_store_errors_end_the_watch() -> None:
    def broken(path: Path) -> sqlite3.Connection:
        raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        watched(open_store=broken)


@pytest.mark.usefixtures("scenario")
def test_a_message_committed_right_after_a_read_is_not_lost(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = itertools.count()

    def racing(conn: sqlite3.Connection, cursor: int, **options: Any) -> Any:
        found = batch(conn, cursor, **options)
        if next(reads) == 0:
            ok(cb, "--as", "enki", "group", "send", "ops", "late")()
        return found

    monkeypatch.setattr(admin, "batch", racing)
    events, _ = watched(ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"), lambda: None)
    assert seqs(events) == [[4], [5]]


@pytest.mark.usefixtures("scenario")
def test_text_mode_prints_messages_read_with_a_snapshot(cb: Callboard) -> None:
    def both() -> None:
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm")()
        ok(cb, "--as", "enki", "group", "create", "fresh", "--members", "nanna")()

    lines: list[str] = []
    seams = Seams(Script(both), lines.append, file_identity, open_watched)
    assert stream(store(), 1.0, text_formats(store()), seams) == 0
    assert lines == [
        f"watching {store()}: 2 conversations, cursor 3",
        f"watching {store()}: 3 conversations, cursor 4",
        "#4  group:ops  nanna: lgtm",
    ]


@pytest.mark.usefixtures("scenario")
def test_text_mode_drains_a_backlog_that_arrives_with_a_snapshot(cb: Callboard) -> None:
    def both() -> None:
        insert("group:ops", "enki", [f"bulk {index}" for index in range(450)])
        ok(cb, "--as", "enki", "group", "create", "fresh", "--members", "nanna")()

    lines: list[str] = []
    seams = Seams(Script(both), lines.append, file_identity, open_watched)
    assert stream(store(), 1.0, text_formats(store()), seams) == 0
    assert [line for line in lines if line.startswith("#")] == [
        f"#{seq}  group:ops  enki: bulk {seq - 4}" for seq in range(4, 454)
    ]


@pytest.mark.usefixtures("scenario")
def test_a_snapshot_is_read_in_one_transaction(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("utu", None))
    changed = ok(cb, "--as", "enki", "group", "add", "ops", "utu")
    original = observe._fingerprint
    calls = itertools.count()

    def racing(conn: sqlite3.Connection, **options: bool) -> str:
        found = original(conn, **options)
        if next(calls) == 0:
            changed()
        return found

    monkeypatch.setattr(observe, "_fingerprint", racing)
    events, _ = watched(lambda: None)
    assert [summary(event, "group:ops")["members"] for event in events] == [
        ["enki", "nanna", "niels"],
        ["enki", "nanna", "niels", "utu"],
    ]


@pytest.mark.usefixtures("scenario")
def test_a_backlog_drains_in_batches_without_waiting() -> None:
    events, script = watched(
        lambda: insert("group:ops", "enki", [f"bulk {index}" for index in range(450)])
    )
    assert [len(batch) for batch in seqs(events)] == [200, 200, 50]
    assert events[-1]["cursor"] == 453
    assert script.waits == [0.25, 0, 0, 0.25]


@pytest.mark.usefixtures("scenario")
def test_watch_text_lines(cb: Callboard) -> None:
    lines: list[str] = []
    script = Script(ok(cb, "--as", "enki", "group", "send", "ops", "ship it\nnow"))
    seams = Seams(script, lines.append, file_identity, open_watched)
    assert stream(store(), 1.0, text_formats(store()), seams) == 0
    assert lines == [
        f"watching {store()}: 2 conversations, cursor 3",
        "#4  group:ops  enki: ship it",
    ]


@pytest.mark.usefixtures("scenario")
def test_text_mode_prints_a_snapshot_line_when_a_message_is_deleted(cb: Callboard) -> None:
    lines: list[str] = []
    script = Script(
        ok(
            cb,
            "admin",
            "delete",
            "cb_000000000002",
            "--no-reason",
            "--acknowledge-operator",
        )
    )
    seams = Seams(script, lines.append, file_identity, open_watched)
    assert stream(store(), 1.0, text_formats(store()), seams) == 0
    assert lines == [f"watching {store()}: 2 conversations, cursor 3"] * 2


@pytest.mark.usefixtures("scenario")
def test_watch_command_stops_when_stdin_is_closed(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader, writer = os.pipe()
    os.close(writer)
    with open(reader, encoding="utf-8") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        result = cb("admin", "watch", "--json")
    assert (result.code, result.err) == (0, "")
    assert [json.loads(line)["event"] for line in result.out.splitlines()] == ["snapshot"]


def test_stdin_wait_sees_data_then_eof() -> None:
    reader, writer = os.pipe()
    with open(reader, encoding="utf-8") as stdin:
        wait = stdin_wait(stdin)
        assert wait(0) is True
        os.write(writer, b"x")
        assert wait(1) is True
        os.close(writer)
        assert wait(1) is False


def test_stdin_wait_treats_a_bad_descriptor_as_eof() -> None:
    reader, writer = os.pipe()
    os.close(reader)
    os.close(writer)

    class Closed(io.StringIO):
        def fileno(self) -> int:
            return reader

    assert stdin_wait(Closed())(0) is False


def test_stdin_wait_without_a_pipe_only_sleeps() -> None:
    assert stdin_wait(None)(0) is True


def test_print_line_prints_one_line(capsys: pytest.CaptureFixture[str]) -> None:
    print_line("hello")
    assert capsys.readouterr().out == "hello\n"


def test_file_identity(tmp_path: Path) -> None:
    present = tmp_path / "present"
    present.touch()
    assert file_identity(present) == (present.stat().st_dev, present.stat().st_ino)
    assert file_identity(tmp_path / "absent") is None
    with pytest.raises(CallboardError, match="cannot stat store") as raised:
        file_identity(tmp_path / ("x" * 5000))
    assert raised.value.code == "store_unavailable"


@pytest.mark.parametrize("interval", ["0", "11", "x", "nan"])
def test_interval_is_bounded(cb: Callboard, interval: str) -> None:
    result = cb("admin", "watch", "--interval", interval, "--json")
    assert result.code == 2
    assert result.json()["error"]["message"] == (
        f"argument --interval: must be a number of seconds from 0.05 to 10, got '{interval}'"
    )


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        pytest.param(("--interval", "0.5"), (0.5, False), id="interval"),
        pytest.param(("--chats-only",), (0.25, True), id="chats-only"),
    ],
)
def test_watch_options_reach_the_stream(
    cb: Callboard,
    monkeypatch: pytest.MonkeyPatch,
    argv: tuple[str, ...],
    expected: tuple[float, bool],
) -> None:
    seen: list[tuple[float, bool]] = []

    def fake(path: Path, interval: float, formats: Any, seams: Any, *, chats_only: bool) -> int:
        seen.append((interval, chats_only))
        return 0

    monkeypatch.setattr(admin, "stream", fake)
    assert cb("admin", "watch", *argv).code == 0
    assert seen == [expected]


def next_line(lines: "queue.Queue[str]", deadline: float) -> dict[str, Any]:
    event: dict[str, Any] = json.loads(lines.get(timeout=max(deadline - time.monotonic(), 0)))
    return event


@contextmanager
def running_watch() -> Iterator[tuple[subprocess.Popen[str], "queue.Queue[str]"]]:
    command = [sys.executable, "-m", "callboard", "admin", "watch", "--json", "--interval", "0.05"]
    lines: queue.Queue[str] = queue.Queue()
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as process:
        assert process.stdout is not None
        output = process.stdout

        def pump() -> None:
            for line in output:
                lines.put(line)

        reader = threading.Thread(target=pump)
        reader.start()
        try:
            yield process, lines
        finally:
            process.kill()
            reader.join(timeout=5)


@pytest.mark.usefixtures("scenario")
def test_watch_end_to_end(cb: Callboard) -> None:
    with running_watch() as (process, lines):
        deadline = time.monotonic() + 10
        first = next_line(lines, deadline)
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm")()
        event = next_line(lines, deadline)
        while event["event"] != "messages":
            event = next_line(lines, deadline)
        assert process.stdin is not None
        process.stdin.close()
        assert process.wait(timeout=5) == 0
    assert (first["event"], first["cursor"]) == ("snapshot", 3)
    assert [(item["seq"], item["body"]) for item in event["messages"]] == [(4, "lgtm")]


def set_schema_version(version: int) -> None:
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(version),))


@pytest.mark.usefixtures("scenario")
def test_a_running_watch_fails_like_a_fresh_one_after_an_upgrade_in_place(cb: Callboard) -> None:
    with running_watch() as (process, lines):
        deadline = time.monotonic() + 10
        assert next_line(lines, deadline)["event"] == "snapshot"
        set_schema_version(len(MIGRATIONS) + 1)
        ended = next_line(lines, deadline)
        code = process.wait(timeout=5)
    fresh = cb("admin", "watch", "--json")
    assert (code, ended) == (fresh.code, fresh.json())
    assert (code, ended["error"]["code"]) == (1, "schema_too_new")


@pytest.mark.usefixtures("scenario")
@pytest.mark.parametrize("mode", ["json", "text"])
@pytest.mark.parametrize("chats_only", [False, True], ids=["everything", "chats-only"])
def test_an_upgrade_past_the_supported_schema_prints_nothing_more(
    mode: str, chats_only: bool
) -> None:
    lines: list[str] = []
    script = Script(lambda: set_schema_version(len(MIGRATIONS) + 1), lambda: None)
    seams = Seams(script, lines.append, file_identity, open_watched)
    formats = {
        "json": json_formats(store(), attachments_dir(os.environ)),
        "text": text_formats(store()),
    }[mode]
    with pytest.raises(CallboardError) as raised:
        stream(store(), 0.25, formats, seams, chats_only=chats_only)
    assert raised.value.code == "schema_too_new"
    assert len(lines) == 1


def test_a_supported_upgrade_in_place_sends_a_snapshot_and_goes_on() -> None:
    path = store()
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:-1])
        join_participant(conn, "enki", "human", None, CLOCK)
        join_participant(conn, "nanna", "human", None, CLOCK)
        ensure_dm(conn, "enki", "nanna", CLOCK)
    insert("dm:enki:nanna", "enki", ["before"])
    events, _ = watched(
        lambda: open_store(path).close(), lambda: insert("dm:enki:nanna", "enki", ["after"])
    )
    assert [(event["event"], event["cursor"]) for event in events] == [
        ("snapshot", 1),
        ("snapshot", 1),
        ("messages", 2),
    ]


def relay_group() -> None:
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at, peer, direct_attested)"
            " VALUES ('studio/alex', 'human', ?, 'studio', 1)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:relay', 'group', 'relay', 'studio/alex', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO group_instances"
            " (id, conversation_id, home, name, version, shared, remote_open)"
            " VALUES ('relay', 'group:relay', 'studio', 'relay', 1, 1, 0)"
        )


def relay_hidden_post(position: int) -> None:
    message_id = f"cb_relay{position:07d}"
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES (?, 'group:relay', 'studio/alex', 'not for this machine', ?)",
            (message_id, CLOCK),
        )
        conn.execute(
            "INSERT INTO group_posts (message_id, instance_id, position) VALUES (?, 'relay', ?)",
            (message_id, position),
        )
        conn.execute("INSERT INTO group_audience VALUES (?, 'studio/alex', 1)", (message_id,))


def queue_to_studio(message_id: str) -> Step:
    def step() -> None:
        with closing(open_store(store())) as conn:
            draft = Message(message_id, "dm:enki:studio/alex", "enki", "logs", None, CLOCK)
            queue_direct(conn, "laptop", draft, "studio/alex", ping="none")

    return step


@pytest.mark.usefixtures("scenario")
def test_an_archive_event_after_hidden_posts_keeps_the_cursor(cb: Callboard) -> None:
    with closing(open_store(store())) as conn:
        pin_machine(conn, "laptop")
    relay_group()
    queue_to_studio("cb_00000000000a")()
    events, _ = watched(
        lambda: relay_hidden_post(1),
        lambda: relay_hidden_post(2),
        archiving(cb, "archive", "group:ops"),
        settle_studio_delivery,
        archiving(cb, "restore", "group:ops"),
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"),
        lambda: None,
    )
    assert [(event["event"], event["cursor"]) for event in events] == [
        ("snapshot", 4),
        ("messages", 4),
        ("message_status", 4),
        ("messages", 4),
        ("messages", 7),
    ]
    assert seqs(events) == [[], [], [7]]
    assert [archived(event) for event in (events[1], events[3])] == [
        [("group:ops", True)],
        [("group:ops", False)],
    ]
    assert events[0]["status_cursor"] < events[2]["status_cursor"]
    assert [item["id"] for item in events[2]["updates"]] == ["cb_00000000000a"]


@pytest.mark.usefixtures("scenario")
def test_a_deletion_sends_a_snapshot_with_a_later_status_cursor(cb: Callboard) -> None:
    deleted = "cb_000000000002"
    events, _ = watched(
        ok(cb, "admin", "delete", deleted, "--no-reason", "--acknowledge-operator"), lambda: None
    )
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    assert events[0]["status_cursor"] < events[1]["status_cursor"]
    (update,) = cb("admin", "message-status", "group:ops", deleted, "--json").json()["updates"]
    assert update["deleted"] is True


@pytest.mark.usefixtures("scenario")
def test_a_snapshot_replaces_a_delivery_change_read_with_it(cb: Callboard) -> None:
    seed(("utu", None))
    with closing(open_store(store())) as conn:
        pin_machine(conn, "laptop")
    relay_group()
    queue_to_studio("cb_00000000000a")()

    def both() -> None:
        settle_studio_delivery()
        ok(cb, "--as", "enki", "group", "add", "ops", "utu")()

    events, _ = watched(both, lambda: None)
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    assert events[0]["status_cursor"] < events[1]["status_cursor"]


def archiving(cb: Callboard, verb: str, *conversation_ids: str) -> Step:
    def step() -> None:
        seed(("operator", None))
        for conversation_id in conversation_ids:
            ok(cb, "--as", "operator", verb, conversation_id)()

    return step


def archived(event: dict[str, Any]) -> list[tuple[str, bool]]:
    return [(item["id"], item["archived"]) for item in event["conversations"]]


@pytest.mark.usefixtures("scenario")
def test_batch_reports_archive_changes_against_the_known_set(cb: Callboard) -> None:
    archiving(cb, "archive", "group:ops")()
    with opened() as conn:
        changed, revision = batch(conn, 3)
        settled, again = batch(conn, 3, known_archived=revision.archived_ids)
        restored, cleared = batch(conn, 3, known_archived=frozenset({"group:ops", "dm:enki:nanna"}))
    assert revision.archived_ids == frozenset({"group:ops"})
    assert (changed.cursor, changed.messages, changed.full) == (3, (), False)
    assert [(item.conversation.id, item.conversation.archived) for item in changed.touched] == [
        ("group:ops", True)
    ]
    assert (settled.messages, settled.touched, again) == ((), (), revision)
    assert [(item.conversation.id, item.conversation.archived) for item in restored.touched] == [
        ("dm:enki:nanna", False)
    ]
    assert cleared == revision


@pytest.mark.usefixtures("scenario")
def test_archiving_keeps_the_structural_fingerprint(cb: Callboard) -> None:
    before = fingerprint_now()
    archiving(cb, "archive", "group:ops", "dm:enki:nanna")()
    assert fingerprint_now() == before


@pytest.mark.usefixtures("scenario")
def test_archive_and_restore_emit_metadata_only_messages_events(cb: Callboard) -> None:
    events, _ = watched(
        archiving(cb, "archive", "group:ops"),
        lambda: None,
        archiving(cb, "restore", "group:ops"),
    )
    assert [(event["event"], event["cursor"]) for event in events] == [
        ("snapshot", 3),
        ("messages", 3),
        ("messages", 3),
    ]
    assert [event["messages"] for event in events[1:]] == [[], []]
    assert [archived(event) for event in events[1:]] == [
        [("group:ops", True)],
        [("group:ops", False)],
    ]
    assert summary(events[1], "group:ops")["last"]["seq"] == 3


@pytest.mark.usefixtures("scenario")
def test_an_archive_and_a_send_in_one_poll_arrive_once(cb: Callboard) -> None:
    def other() -> None:
        archiving(cb, "archive", "dm:enki:nanna")()
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm")()

    def same() -> None:
        archiving(cb, "archive", "group:ops")()
        ok(cb, "--as", "nanna", "group", "send", "ops", "again")()

    events, _ = watched(other, lambda: None, same, lambda: None)
    assert [event["event"] for event in events] == ["snapshot", "messages", "messages"]
    assert seqs(events) == [[4], [5]]
    assert [event["cursor"] for event in events[1:]] == [4, 5]
    assert [archived(event) for event in events[1:]] == [
        [("group:ops", False), ("dm:enki:nanna", True)],
        [("group:ops", True)],
    ]
    assert summary(events[2], "group:ops")["last"]["seq"] == 5


@pytest.mark.usefixtures("scenario")
def test_a_watch_of_an_all_archived_store_still_shows_everything(cb: Callboard) -> None:
    archiving(cb, "archive", "group:ops", "dm:enki:nanna")()
    events, _ = watched(ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"))
    assert [archived(event) for event in events] == [
        [("group:ops", True), ("dm:enki:nanna", True)],
        [("group:ops", True)],
    ]
    assert seqs(events) == [[4]]


@pytest.mark.usefixtures("scenario")
def test_text_mode_prints_only_real_messages_around_archive_changes(cb: Callboard) -> None:
    lines: list[str] = []
    script = Script(
        archiving(cb, "archive", "group:ops"),
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"),
        archiving(cb, "restore", "group:ops"),
    )
    seams = Seams(script, lines.append, file_identity, open_watched)
    assert stream(store(), 1.0, text_formats(store()), seams) == 0
    assert lines == [
        f"watching {store()}: 2 conversations, cursor 3",
        "#4  group:ops  nanna: lgtm",
    ]


def test_watch_reads_an_unmigrated_store_without_changing_it() -> None:
    path = store()
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:-1])
        join_participant(conn, "enki", "human", None, CLOCK)
        join_participant(conn, "nanna", "agent", "sess-nanna", CLOCK)
        ensure_dm(conn, "enki", "nanna", CLOCK)
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', ?)",
            (CLOCK,),
        )
    insert("dm:enki:nanna", "enki", ["hello"])
    insert("group:ops", "enki", ["kickoff"])
    events, _ = watched(lambda: insert("group:ops", "enki", ["legacy"]))
    assert [archived(event) for event in events] == [
        [("group:ops", False), ("dm:enki:nanna", False)],
        [("group:ops", False)],
    ]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone() == (
            str(len(MIGRATIONS) - 1),
        )


def renames(cb: Callboard, *names: str) -> Step:
    def step() -> None:
        for old, new in itertools.pairwise(names):
            ok(cb, "--as", "enki", "group", "rename", old, new)()

    return step


@pytest.mark.usefixtures("scenario")
def test_a_rename_emits_a_snapshot_with_the_alias(cb: Callboard) -> None:
    events, _ = watched(renames(cb, "ops", "standup"))
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    renamed = summary(events[1], "group:standup")
    assert (renamed["name"], renamed["aliases"], renamed["messages"]) == (
        "standup",
        ["group:ops"],
        2,
    )


@pytest.mark.usefixtures("scenario")
def test_a_rename_out_and_back_between_ticks_emits_a_snapshot(cb: Callboard) -> None:
    events, _ = watched(renames(cb, "ops", "standup", "ops"))
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    assert summary(events[1], "group:ops")["aliases"] == ["group:standup"]


@pytest.mark.usefixtures("scenario")
def test_a_description_change_emits_a_snapshot(cb: Callboard) -> None:
    events, _ = watched(ok(cb, "--as", "enki", "group", "describe", "ops", "release train"))
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    assert summary(events[1], "group:ops")["description"] == "release train"


@pytest.mark.usefixtures("scenario")
def test_a_forced_delete_emits_a_snapshot_without_the_group(cb: Callboard) -> None:
    def delete() -> None:
        seed(("operator", None))
        ok(cb, "group", "remove", "ops", "--force", "--as", "operator")()

    events, _ = watched(delete)
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    assert [item["id"] for item in events[1]["conversations"]] == ["dm:enki:nanna"]


@pytest.mark.usefixtures("scenario")
def test_a_group_deleted_and_recreated_within_one_tick_emits_a_snapshot(cb: Callboard) -> None:
    def recreate() -> None:
        seed(("operator", None))
        ok(cb, "group", "remove", "ops", "--force", "--as", "operator")()
        ok(cb, "--as", "enki", "group", "create", "ops", "--members", "nanna,niels")()
        insert("group:ops", "enki", ["fresh start"])

    events, _ = watched(recreate)
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    recreated = summary(events[1], "group:ops")
    assert (recreated["messages"], recreated["last"]["preview"]) == (1, "fresh start")


def test_watch_reads_a_version_16_store_without_changing_it() -> None:
    path = store()
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:16])
        join_participant(conn, "enki", "human", None, CLOCK)
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO members (conversation_id, handle, role, joined_at)"
            " VALUES ('group:ops', 'enki', 'member', ?)",
            (CLOCK,),
        )
    insert("group:ops", "enki", ["kickoff"])
    events, _ = watched(lambda: insert("group:ops", "enki", ["later"]))
    assert [event["event"] for event in events] == ["snapshot", "messages"]
    found = summary(events[1], "group:ops")
    assert (found["description"], found["aliases"], found["messages"]) == (None, [], 2)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone() == (
            "16",
        )


def mails(sender: str, recipient: str, subject: str) -> tuple[str, ...]:
    return ("--as", sender, "mail", "send", "--to", recipient, "--subject", subject, "draft")


def send_mail(cb: Callboard) -> dict[str, Any]:
    sent = cb(*mails("enki", "nanna", "plan"), "--json")
    assert sent.code == 0, sent.err
    message: dict[str, Any] = sent.json()["message"]
    return message


def delete_as_operator(cb: Callboard, message_id: str) -> Step:
    return ok(cb, "admin", "delete", message_id, "--acknowledge-operator", "--no-reason")


@pytest.mark.usefixtures("scenario")
def test_a_chats_only_snapshot_matches_the_golden(cb: Callboard) -> None:
    send_mail(cb)
    events, _ = watched(chats_only=True)
    snapshot = load_golden("admin-watch-chats-snapshot.json")
    assert isinstance(snapshot, dict)
    identity = file_identity(store())
    assert identity is not None
    assert events == [
        {**snapshot, "store": str(store()), "store_identity": f"{identity[0]}:{identity[1]}"}
    ]


@pytest.mark.usefixtures("scenario")
def test_the_default_watch_still_carries_mail(cb: Callboard) -> None:
    events, _ = watched(ok(cb, *mails("enki", "nanna", "plan")))
    assert [item["kind"] for item in events[1]["conversations"]] == ["mail", "group", "dm"]
    assert "other_conversations" not in events[1]


@pytest.mark.usefixtures("scenario")
@pytest.mark.parametrize("change", ["new", "reply", "delete", "archive"])
def test_a_chats_only_watch_is_silent_about_mail(cb: Callboard, change: str) -> None:
    mail = send_mail(cb)
    steps = {
        "new": ok(cb, *mails("nanna", "enki", "other")),
        "reply": ok(cb, "--as", "nanna", "mail", "reply", mail["id"], "looks good"),
        "delete": delete_as_operator(cb, mail["id"]),
        "archive": archiving(cb, "archive", mail["conversation"]),
    }
    everything, _ = watched(chats_only=True)
    events, _ = watched(steps[change], lambda: None, chats_only=True)
    assert events == everything


@pytest.mark.usefixtures("scenario")
def test_chats_behind_a_long_run_of_mail_arrive_once(cb: Callboard) -> None:
    mail = send_mail(cb)["conversation"]

    def mixed() -> None:
        insert(mail, "enki", ["draft"] * (MAX_BATCH + 50))
        insert("group:ops", "enki", ["after the mail"])
        insert(mail, "enki", ["draft"] * 5)
        insert("dm:enki:nanna", "nanna", ["last"])

    events, script = watched(mixed, lambda: None, chats_only=True)
    first = 4 + MAX_BATCH + 51
    assert seqs(events) == [[first, first + 6]]
    assert events[1]["cursor"] == first + 6
    assert [item["id"] for item in events[1]["conversations"]] == ["dm:enki:nanna", "group:ops"]
    assert 0 not in script.waits


@pytest.mark.usefixtures("scenario")
def test_a_chat_deletion_resyncs_a_chats_only_watch_without_mail(cb: Callboard) -> None:
    send_mail(cb)
    events, _ = watched(delete_as_operator(cb, "cb_000000000001"), chats_only=True)
    assert [event["event"] for event in events] == ["snapshot", "snapshot"]
    assert [item["id"] for item in events[1]["conversations"]] == ["group:ops", "dm:enki:nanna"]
    assert summary(events[1], "dm:enki:nanna")["last"]["deleted"] is True


@pytest.mark.usefixtures("scenario")
def test_a_chats_only_watch_reports_chat_archive_changes(cb: Callboard) -> None:
    events, _ = watched(archiving(cb, "archive", "group:ops"), chats_only=True)
    assert events[1] == load_golden("admin-watch-archive.json")


@pytest.mark.usefixtures("scenario")
def test_an_archive_event_after_hidden_mail_keeps_the_cursor(cb: Callboard) -> None:
    mail = send_mail(cb)["conversation"]
    events, _ = watched(
        lambda: insert(mail, "enki", ["draft"] * 2),
        archiving(cb, "archive", "group:ops"),
        lambda: insert(mail, "enki", ["draft"]),
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"),
        lambda: None,
        chats_only=True,
    )
    assert [(event["event"], event["cursor"]) for event in events] == [
        ("snapshot", 4),
        ("messages", 4),
        ("messages", 8),
    ]
    assert archived(events[1]) == [("group:ops", True)]
    assert seqs(events) == [[], [8]]


@pytest.mark.usefixtures("ringing")
def test_the_first_mail_tells_a_chats_only_watch_the_store_is_in_use(cb: Callboard) -> None:
    seed(("enki", None), ("nanna", None))
    events, _ = watched(
        ok(cb, *mails("enki", "nanna", "one")),
        ok(cb, *mails("enki", "nanna", "two")),
        ok(cb, "--as", "enki", "dm", "nanna", "hello"),
        chats_only=True,
    )
    assert [
        (event["event"], event["other_conversations"], [c["id"] for c in event["conversations"]])
        for event in events
    ] == [
        ("snapshot", False, []),
        ("snapshot", True, []),
        ("snapshot", True, ["dm:enki:nanna"]),
    ]


def test_a_chats_only_watch_of_a_missing_store_has_no_other_conversations() -> None:
    events, _ = watched(chats_only=True)
    assert (events[0]["conversations"], events[0]["other_conversations"]) == ([], False)


def test_a_chats_only_watch_keeps_chat_delivery_updates(cb: Callboard) -> None:
    seed(("enki", None), ("nanna", None))
    mail = send_mail(cb)
    with closing(open_store(store())) as conn:
        pin_machine(conn, "laptop")
        incoming = Direct(
            Origin("studio", "1" * 32),
            "studio/alex",
            "laptop/enki",
            "human",
            "I can reproduce it here",
            None,
            CLOCK,
            "none",
        )
        receive_direct(conn, incoming, "cb_00000000000a")
        draft = Message("cb_00000000000b", "dm:enki:studio/alex", "enki", "Thanks", None, CLOCK)
        queue_direct(conn, "laptop", draft, "studio/alex", ping="none")

    def both() -> None:
        delete_as_operator(cb, mail["id"])()
        settle_studio_delivery()

    events, _ = watched(both, chats_only=True)
    assert [event["event"] for event in events] == ["snapshot", "message_status"]
    assert [item["id"] for item in events[1]["updates"]] == ["cb_00000000000b"]


@pytest.mark.usefixtures("scenario")
def test_chats_only_text_mode_leaves_out_mail(cb: Callboard) -> None:
    send_mail(cb)
    lines: list[str] = []
    script = Script(
        ok(cb, *mails("nanna", "enki", "other")),
        ok(cb, "--as", "nanna", "group", "send", "ops", "lgtm"),
        ok(cb, "--as", "niels", "dm", "enki", "hello"),
    )
    seams = Seams(script, lines.append, file_identity, open_watched)
    assert stream(store(), 1.0, text_formats(store()), seams, chats_only=True) == 0
    assert lines == [
        f"watching {store()}: 2 conversations, cursor 4",
        "#6  group:ops  nanna: lgtm",
        f"watching {store()}: 3 conversations, cursor 7",
        "#7  dm:enki:niels  niels: hello",
    ]
