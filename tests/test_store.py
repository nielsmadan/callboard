import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from callboard.errors import CallboardError
from callboard.store import (
    BUSY_TIMEOUT_SECONDS,
    MIGRATIONS,
    WAL_RETRY_SECONDS,
    connect,
    enable_wal,
    join_participant,
    migrate,
    migrate_invitations,
    open_readonly,
    open_store,
    prune_candidates,
    prune_participants,
    read_transaction,
    record_agent_activity,
    require_invitation,
    schema_version,
    write,
)
from helpers import CLOCK, NEXT_WEEK

TABLES = [
    "attachments",
    "conversations",
    "invitations",
    "members",
    "mentions",
    "messages",
    "meta",
    "participants",
    "receipts",
    "screening_audit",
]


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        " ORDER BY name"
    )
    return [row[0] for row in rows]


def test_open_creates_a_private_store_at_the_current_schema(tmp_path: Path) -> None:
    path = tmp_path / "data" / "callboard.sqlite"
    conn = open_store(path)
    try:
        assert schema_version(conn) == len(MIGRATIONS)
        assert _tables(conn) == TABLES
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        conn.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_reopening_keeps_rows_and_version(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    conn = open_store(path)
    conn.execute(
        "INSERT INTO participants (handle, kind, route, created_at) VALUES ('a', 'human', NULL, 't')"
    )
    conn.close()
    conn = open_store(path)
    try:
        assert schema_version(conn) == len(MIGRATIONS)
        assert [row["handle"] for row in conn.execute("SELECT handle FROM participants")] == ["a"]
    finally:
        conn.close()


def test_a_later_migration_is_applied_forward_once(tmp_path: Path) -> None:
    conn = open_store(tmp_path / "callboard.sqlite")
    later = (*MIGRATIONS, ("ALTER TABLE participants ADD COLUMN note TEXT",))
    try:
        migrate(conn, later)
        migrate(conn, later)
        assert schema_version(conn) == len(MIGRATIONS) + 1
        columns = [row[1] for row in conn.execute("PRAGMA table_info(participants)")]
        assert columns[-1] == "note"
    finally:
        conn.close()


def test_an_invitation_only_v4_store_gains_participant_activity(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:3])
        conn.executescript(
            """CREATE TABLE invitations (
                id TEXT PRIMARY KEY,
                sender TEXT NOT NULL REFERENCES participants (handle),
                session_id TEXT NOT NULL,
                recipient TEXT REFERENCES participants (handle),
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                ping_state TEXT NOT NULL DEFAULT 'pending',
                bellhop_id TEXT,
                read_at TEXT
            );
            UPDATE meta SET value = '4' WHERE key = 'schema_version';
            INSERT INTO participants VALUES ('lead', 'human', NULL, 't');
            INSERT INTO invitations VALUES (
                'ci_000000000001', 'lead', 'session', NULL, 'crew invite', 't',
                'sent', 'bh_000000000001', 'later'
            );"""
        )
    with closing(open_store(path)) as conn:
        migrate_invitations(conn)
        item = require_invitation(conn, "ci_000000000001")
        assert (item.body, item.ping_state, item.bellhop_id, item.read_at, item.effective_ping) == (
            "crew invite",
            "sent",
            "bh_000000000001",
            "later",
            None,
        )
        assert dict(conn.execute("SELECT key, value FROM meta").fetchall()) == {
            "schema_version": str(len(MIGRATIONS)),
            "invitations_schema_version": "1",
        }
        assert tuple(
            conn.execute("SELECT last_active_at, pruned_at FROM participants").fetchone()
        ) == (
            "t",
            None,
        )


def test_a_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    newer = len(MIGRATIONS) + 1
    conn = open_store(path)
    conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (newer,))
    conn.close()
    with pytest.raises(CallboardError) as caught:
        open_store(path)
    assert (caught.value.code, caught.value.exit_code, str(caught.value)) == (
        "schema_too_new",
        1,
        (
            f"store schema version {newer} is newer than this callboard supports ({len(MIGRATIONS)});"
            " upgrade callboard"
        ),
    )


def test_an_unwritable_directory_makes_the_store_unavailable(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    with pytest.raises(CallboardError) as caught:
        open_store(locked / "callboard.sqlite")
    assert (caught.value.code, caught.value.exit_code) == ("store_unavailable", 1)
    assert str(caught.value).startswith(f"cannot open store {locked / 'callboard.sqlite'}: ")


def test_a_corrupt_file_makes_the_store_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    path.write_bytes(b"not a database, just some bytes that are long enough" * 20)
    with pytest.raises(CallboardError) as caught:
        open_store(path)
    assert caught.value.code == "store_unavailable"


def test_a_failed_write_rolls_back(tmp_path: Path) -> None:
    conn = open_store(tmp_path / "callboard.sqlite")
    try:
        with pytest.raises(sqlite3.IntegrityError), write(conn):
            conn.execute(
                "INSERT INTO participants (handle, kind, route, created_at)"
                " VALUES ('a', 'human', NULL, 't')"
            )
            conn.execute(
                "INSERT INTO participants (handle, kind, route, created_at)"
                " VALUES ('a', 'human', NULL, 't')"
            )
        assert conn.execute("SELECT count(*) FROM participants").fetchone()[0] == 0
        assert not conn.in_transaction
    finally:
        conn.close()


def test_an_existing_directory_and_file_are_made_private(tmp_path: Path) -> None:
    directory = tmp_path / "data"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    path = directory / "callboard.sqlite"
    path.touch(mode=0o644)
    path.chmod(0o644)
    open_store(path).close()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_failed_commit_rolls_back(tmp_path: Path) -> None:
    conn = open_store(tmp_path / "callboard.sqlite")
    try:
        with pytest.raises(sqlite3.IntegrityError), write(conn):
            conn.execute("PRAGMA defer_foreign_keys = ON")
            conn.execute(
                "INSERT INTO conversations (id, kind, created_by, created_at)"
                " VALUES ('dm:a:b', 'dm', 'nobody', 't')"
            )
        assert not conn.in_transaction
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_migration_applied_meanwhile_by_another_process_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    later = (*MIGRATIONS, ("ALTER TABLE participants ADD COLUMN note TEXT",))
    slow = open_store(path)
    fast = open_store(path)

    class Racing(tuple[tuple[str, ...], ...]):
        def __iter__(self) -> Iterator[tuple[str, ...]]:
            migrate(fast, later)
            return super().__iter__()

    try:
        migrate(slow, Racing(later))
        assert schema_version(slow) == len(MIGRATIONS) + 1
        columns = [row[1] for row in slow.execute("PRAGMA table_info(participants)")]
        assert columns.count("note") == 1
    finally:
        slow.close()
        fast.close()


def _busy() -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


class _Flaky:
    def __init__(self, failures: list[sqlite3.OperationalError]) -> None:
        self.failures = failures
        self.calls: list[str] = []

    def execute(self, sql: str, /) -> object:
        self.calls.append(sql)
        if self.failures:
            raise self.failures.pop(0)
        return None


def test_switching_to_wal_retries_while_another_opener_holds_the_lock() -> None:
    conn = _Flaky([_busy(), _busy()])
    naps: list[float] = []
    enable_wal(conn, now=lambda: 0.0, sleep=naps.append)
    assert conn.calls == ["PRAGMA journal_mode = WAL"] * 3
    assert naps == [WAL_RETRY_SECONDS, WAL_RETRY_SECONDS]


def test_switching_to_wal_gives_up_at_the_busy_deadline() -> None:
    clock = iter([0.0, BUSY_TIMEOUT_SECONDS])
    with pytest.raises(sqlite3.OperationalError):
        enable_wal(_Flaky([_busy()]), now=lambda: next(clock), sleep=lambda _: None)


def test_switching_to_wal_does_not_retry_other_errors() -> None:
    conn = _Flaky([sqlite3.OperationalError("disk I/O error")])
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        enable_wal(conn, now=lambda: 0.0, sleep=lambda _: None)
    assert len(conn.calls) == 1


def test_a_version_1_store_gains_the_lookup_indexes(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:1])
    with closing(open_store(path)) as conn:
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert schema_version(conn) == len(MIGRATIONS)
    assert {"receipts_recipient", "attachments_message"} <= indexes


def test_a_readonly_store_refuses_writes_and_keeps_the_busy_timeout(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    open_store(path).close()
    conn = open_readonly(path, busy_timeout=1.0)
    assert conn is not None
    with closing(conn):
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1000
        with pytest.raises(sqlite3.OperationalError, match=r"readonly|query_only"):
            conn.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")


def test_a_store_path_that_cannot_be_opened_is_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    path.mkdir()
    with pytest.raises(CallboardError) as caught:
        open_readonly(path)
    assert caught.value.code == "store_unavailable"
    assert str(caught.value).startswith(f"cannot open store {path}: ")


def test_a_failed_read_ends_its_transaction(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    open_store(path).close()
    conn = open_readonly(path)
    assert conn is not None
    with closing(conn):
        with pytest.raises(KeyError), read_transaction(conn):
            conn.execute("SELECT count(*) FROM participants").fetchone()
            raise KeyError("stop")
        assert conn.in_transaction is False


def test_groups_from_before_open_groups_migrate_as_closed(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:2])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'agent', 't')"
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', 't')"
        )
    with closing(open_store(path)) as conn:
        found = conn.execute("SELECT id, open FROM conversations").fetchall()
        assert [tuple(row) for row in found] == [("group:ops", 0)]


def test_pruning_rechecks_handles_after_concurrent_activity(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(open_store(path)) as conn, closing(open_store(path)) as other:
        join_participant(conn, "touched", "agent", None, CLOCK)
        join_participant(conn, "rejoined", "agent", None, CLOCK)
        join_participant(conn, "gone", "agent", None, CLOCK)
        candidates = prune_candidates(conn, CLOCK)
        assert [candidate.handle for candidate in candidates] == ["gone", "rejoined", "touched"]
        assert record_agent_activity(other, "touched", NEXT_WEEK)
        join_participant(other, "rejoined", "agent", None, NEXT_WEEK)
        assert [
            candidate.handle for candidate in prune_participants(conn, candidates, NEXT_WEEK)
        ] == ["gone"]


def test_pruning_rolls_back_the_sweep_when_a_later_update_fails(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        join_participant(conn, "first", "agent", None, CLOCK)
        join_participant(conn, "second", "agent", None, CLOCK)
        conn.execute(
            "CREATE TEMP TRIGGER refuse_prune BEFORE UPDATE OF pruned_at ON participants"
            " WHEN NEW.handle = 'second' BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
        candidates = prune_candidates(conn, CLOCK)
        with pytest.raises(sqlite3.IntegrityError, match="test failure"):
            prune_participants(conn, candidates, NEXT_WEEK)
        assert [candidate.handle for candidate in prune_candidates(conn, CLOCK)] == [
            "first",
            "second",
        ]
