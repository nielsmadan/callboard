import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from callboard.errors import CallboardError
from callboard.models import (
    AuditOutcome,
    Invitation,
    JoinOutcome,
    Message,
    Participant,
    ParticipantKind,
)

BUSY_TIMEOUT_SECONDS = 30.0
WAL_RETRY_SECONDS = 0.02

SCHEMA_V1: tuple[str, ...] = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE participants (
  handle TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('agent', 'human')),
  route TEXT,
  created_at TEXT NOT NULL
)""",
    """CREATE TABLE conversations (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('dm', 'group', 'mail', 'topic')),
  name TEXT,
  subject TEXT,
  project TEXT,
  created_by TEXT NOT NULL REFERENCES participants (handle),
  created_at TEXT NOT NULL
)""",
    """CREATE TABLE members (
  conversation_id TEXT NOT NULL REFERENCES conversations (id),
  handle TEXT NOT NULL REFERENCES participants (handle),
  role TEXT NOT NULL CHECK (role IN ('member', 'from', 'to', 'cc', 'subscriber')),
  joined_at TEXT NOT NULL,
  PRIMARY KEY (conversation_id, handle)
)""",
    """CREATE TABLE messages (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  conversation_id TEXT NOT NULL REFERENCES conversations (id),
  sender TEXT NOT NULL REFERENCES participants (handle),
  body TEXT NOT NULL,
  parent_id TEXT REFERENCES messages (id),
  created_at TEXT NOT NULL
)""",
    "CREATE INDEX messages_conversation ON messages (conversation_id, seq)",
    """CREATE TABLE receipts (
  message_id TEXT NOT NULL REFERENCES messages (id),
  recipient TEXT NOT NULL REFERENCES participants (handle),
  ping TEXT NOT NULL CHECK (ping IN ('none', 'hold', 'idle', 'now')),
  ping_state TEXT CHECK (ping_state IN ('pending', 'sending', 'sent', 'confirmed', 'read', 'failed')),
  bellhop_id TEXT,
  inline INTEGER NOT NULL DEFAULT 0,
  read_at TEXT,
  PRIMARY KEY (message_id, recipient)
)""",
    """CREATE TABLE mentions (
  message_id TEXT NOT NULL REFERENCES messages (id),
  handle TEXT NOT NULL REFERENCES participants (handle),
  PRIMARY KEY (message_id, handle)
)""",
    """CREATE TABLE attachments (
  id TEXT PRIMARY KEY,
  message_id TEXT NOT NULL REFERENCES messages (id),
  sha256 TEXT NOT NULL,
  filename TEXT NOT NULL,
  media_type TEXT NOT NULL,
  size INTEGER NOT NULL
)""",
)

SCHEMA_V2: tuple[str, ...] = (
    "CREATE INDEX receipts_recipient ON receipts (recipient, read_at)",
    "CREATE INDEX attachments_message ON attachments (message_id)",
)

SCHEMA_V3: tuple[str, ...] = (
    "ALTER TABLE conversations ADD COLUMN open INTEGER NOT NULL DEFAULT 0",
)

_LEGACY_ACTIVITY = """WITH activity AS (
  SELECT p.handle, p.kind, p.route,
    max(p.created_at, coalesce(sent.last_sent, p.created_at)) AS last_active_at
  FROM participants p
  LEFT JOIN (SELECT sender, max(created_at) AS last_sent FROM messages GROUP BY sender) sent
    ON sent.sender = p.handle
)"""

_ACTIVITY_BACKFILL = """UPDATE participants SET last_active_at = (
  SELECT activity.last_active_at FROM activity WHERE activity.handle = participants.handle
)"""

SCHEMA_V4: tuple[str, ...] = (
    "ALTER TABLE participants ADD COLUMN last_active_at TEXT",
    "ALTER TABLE participants ADD COLUMN pruned_at TEXT",
    f"{_LEGACY_ACTIVITY}\n{_ACTIVITY_BACKFILL}",
)

SCHEMA_V5: tuple[str, ...] = (
    "ALTER TABLE messages ADD COLUMN flagged INTEGER NOT NULL DEFAULT 0 CHECK (flagged IN (0, 1))",
    (
        "ALTER TABLE conversations ADD COLUMN subject_flagged INTEGER NOT NULL DEFAULT 0"
        " CHECK (subject_flagged IN (0, 1))"
    ),
    """CREATE TABLE screening_audit (
  seq INTEGER PRIMARY KEY,
  attempt_id TEXT NOT NULL UNIQUE,
  conversation_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  recipients TEXT NOT NULL,
  created_at TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('flag', 'reject', 'error')),
  model TEXT,
  score REAL,
  category TEXT,
  error_code TEXT
)""",
    "CREATE INDEX screening_audit_time ON screening_audit (created_at, seq)",
)

MIGRATIONS: tuple[tuple[str, ...], ...] = (SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5)


INVITATIONS_V1: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS invitations (
  id TEXT PRIMARY KEY,
  sender TEXT NOT NULL REFERENCES participants (handle),
  session_id TEXT NOT NULL,
  recipient TEXT REFERENCES participants (handle),
  body TEXT NOT NULL,
  created_at TEXT NOT NULL,
  ping_state TEXT NOT NULL DEFAULT 'pending'
    CHECK (ping_state IN ('pending', 'sending', 'sent', 'confirmed', 'read', 'failed')),
  bellhop_id TEXT,
  read_at TEXT
)""",
    (
        "CREATE INDEX IF NOT EXISTS invitations_unlinked ON invitations (session_id)"
        " WHERE recipient IS NULL"
    ),
    (
        "ALTER TABLE invitations ADD COLUMN effective_ping TEXT"
        " CHECK (effective_ping IN ('hold', 'idle', 'now'))"
    ),
    (
        "CREATE INDEX invitations_pending_ring ON invitations (created_at, id)"
        " WHERE ping_state = 'pending' AND bellhop_id IS NULL"
    ),
)


def has_screening_audit(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'screening_audit'"
        ).fetchone()
        is not None
    )


def insert_audit(
    conn: sqlite3.Connection, message: Message, recipients: Iterable[str], outcome: AuditOutcome
) -> None:
    conn.execute(
        "INSERT INTO screening_audit (attempt_id, conversation_id, sender, recipients, created_at,"
        " action, model, score, category, error_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            message.id,
            message.conversation_id,
            message.sender,
            json.dumps(sorted(recipients)),
            message.created_at,
            outcome.action,
            outcome.model,
            outcome.score,
            outcome.category,
            outcome.error_code,
        ),
    )


class _Executes(Protocol):
    def execute(self, sql: str, /) -> object: ...


def enable_wal(
    conn: _Executes,
    *,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    deadline = now() + BUSY_TIMEOUT_SECONDS
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            busy = getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
            if not busy or now() >= deadline:
                raise
        sleep(WAL_RETRY_SECONDS)


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    try:
        enable_wal(conn)
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def connect_readonly(path: Path, busy_timeout: float = BUSY_TIMEOUT_SECONDS) -> sqlite3.Connection:
    conn = sqlite3.connect(
        path.absolute().as_uri() + "?mode=ro",
        uri=True,
        timeout=busy_timeout,
        isolation_level=None,
    )
    try:
        conn.execute("PRAGMA query_only = ON")
    except BaseException:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def write(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def read_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def schema_version(conn: sqlite3.Connection) -> int:
    meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if meta is None:
        return 0
    row = conn.execute(
        """SELECT CASE WHEN value = '4'
          AND EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'invitations')
          AND NOT EXISTS (
              SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'peer_directory'
          )
          AND NOT EXISTS (
              SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'screening_audit'
          )
          AND NOT EXISTS (
              SELECT 1 FROM pragma_table_info('participants') WHERE name = 'pruned_at'
          )
          AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'invitations_schema_version')
        THEN '3' ELSE value END
        FROM meta WHERE key = 'schema_version'"""
    ).fetchone()
    return int(row[0]) if row else 0


def _apply(conn: sqlite3.Connection, version: int, statements: Sequence[str]) -> None:
    with write(conn):
        if schema_version(conn) >= version:
            return
        # Screening-only v4 stores already have the audit tables and need the activity migration.
        if statements == SCHEMA_V5 and has_screening_audit(conn):
            statements = SCHEMA_V4
        for statement in statements:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (str(version),),
        )


def too_new(current: int, supported: int) -> CallboardError:
    return CallboardError(
        f"store schema version {current} is newer than this callboard supports"
        f" ({supported}); upgrade callboard",
        code="schema_too_new",
    )


def migrate(conn: sqlite3.Connection, migrations: Sequence[Sequence[str]] = MIGRATIONS) -> None:
    current = schema_version(conn)
    if current > len(migrations):
        raise too_new(current, len(migrations))
    for version, statements in enumerate(migrations, start=1):
        if current < version:
            _apply(conn, version, statements)


def _invitation_schema_current(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key = 'invitations_schema_version'").fetchone()
    if row is None:
        return False
    version = int(row[0])
    if version != 1:
        raise CallboardError(
            f"invitation schema version {version} is unsupported; upgrade callboard",
            code="schema_too_new",
        )
    return True


def migrate_invitations(conn: sqlite3.Connection) -> None:
    if _invitation_schema_current(conn):
        return
    with write(conn):
        if _invitation_schema_current(conn):
            return
        for statement in INVITATIONS_V1:
            conn.execute(statement)
        conn.execute("INSERT INTO meta (key, value) VALUES ('invitations_schema_version', '1')")


def _keep_private(path: Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        path.chmod(mode & 0o700)


def open_store(path: Path) -> sqlite3.Connection:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _keep_private(path.parent)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        _keep_private(path)
        conn = connect(path)
    except (OSError, sqlite3.Error) as error:
        raise CallboardError(
            f"cannot open store {path}: {error}", code="store_unavailable"
        ) from error
    try:
        migrate(conn)
        migrate_invitations(conn)
    except sqlite3.Error as error:
        conn.close()
        raise CallboardError(
            f"cannot migrate store {path}: {error}", code="store_unavailable"
        ) from error
    except CallboardError:
        conn.close()
        raise
    return conn


def open_readonly(
    path: Path, busy_timeout: float = BUSY_TIMEOUT_SECONDS
) -> sqlite3.Connection | None:
    try:
        if not path.exists():
            return None
        conn = connect_readonly(path, busy_timeout)
    except (OSError, sqlite3.Error) as error:
        raise CallboardError(
            f"cannot open store {path}: {error}", code="store_unavailable"
        ) from error
    try:
        current = schema_version(conn)
    except sqlite3.Error as error:
        conn.close()
        raise CallboardError(
            f"cannot read store {path}: {error}", code="store_unavailable"
        ) from error
    except BaseException:
        conn.close()
        raise
    if current > len(MIGRATIONS):
        conn.close()
        raise too_new(current, len(MIGRATIONS))
    if current == 0:
        conn.close()
        return None
    return conn


def _participant(row: sqlite3.Row) -> Participant:
    return Participant(
        row["handle"], row["kind"], row["route"], row["created_at"], row["pruned_at"]
    )


def participant(
    conn: sqlite3.Connection, handle: str, *, include_pruned: bool = False
) -> Participant | None:
    row = conn.execute(
        "SELECT * FROM participants WHERE handle = ? AND (pruned_at IS NULL OR ?)",
        (handle, include_pruned),
    ).fetchone()
    return None if row is None else _participant(row)


def _has_participant_activity(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM pragma_table_info('participants') WHERE name = 'pruned_at'"
        ).fetchone()
        is not None
    )


def participants(conn: sqlite3.Connection) -> list[Participant]:
    with read_transaction(conn):
        query = (
            "SELECT * FROM participants WHERE pruned_at IS NULL ORDER BY handle"
            if _has_participant_activity(conn)
            else "SELECT *, NULL AS pruned_at FROM participants ORDER BY handle"
        )
        rows = conn.execute(query).fetchall()
    return [_participant(row) for row in rows]


def participants_with_route(
    conn: sqlite3.Connection, route: str, *, include_pruned: bool = False
) -> list[Participant]:
    rows = conn.execute(
        "SELECT * FROM participants WHERE route = ? AND (pruned_at IS NULL OR ?) ORDER BY handle",
        (route, include_pruned),
    )
    return [_participant(row) for row in rows]


def record_agent_activity(conn: sqlite3.Connection, handle: str, now: str) -> bool:
    with write(conn):
        updated = conn.execute(
            "UPDATE participants SET last_active_at = max(coalesce(last_active_at, created_at), ?)"
            " WHERE handle = ? AND kind = 'agent' AND pruned_at IS NULL",
            (now, handle),
        )
    return updated.rowcount == 1


@dataclass(frozen=True)
class PruneCandidate:
    handle: str
    route: str | None
    last_active_at: str


_PRUNE_CANDIDATES = """SELECT handle, route,
  coalesce(last_active_at, created_at) AS last_active_at
FROM participants
WHERE kind = 'agent' AND pruned_at IS NULL AND coalesce(last_active_at, created_at) <= ?
ORDER BY handle"""

_LEGACY_CANDIDATE_FILTER = """SELECT handle, route, last_active_at FROM activity
WHERE kind = 'agent' AND last_active_at <= ? ORDER BY handle"""

_LEGACY_PRUNE_CANDIDATES = f"{_LEGACY_ACTIVITY}\n{_LEGACY_CANDIDATE_FILTER}"


def prune_candidates(conn: sqlite3.Connection, cutoff: str) -> list[PruneCandidate]:
    with read_transaction(conn):
        query = _PRUNE_CANDIDATES if _has_participant_activity(conn) else _LEGACY_PRUNE_CANDIDATES
        rows = conn.execute(query, (cutoff,)).fetchall()
    return [PruneCandidate(row["handle"], row["route"], row["last_active_at"]) for row in rows]


def prune_participants(
    conn: sqlite3.Connection, candidates: Sequence[PruneCandidate], now: str
) -> list[PruneCandidate]:
    sql = (
        "UPDATE participants SET pruned_at = ?"
        " WHERE handle = ? AND kind = 'agent' AND pruned_at IS NULL AND route IS ?"
        " AND coalesce(last_active_at, created_at) = ?"
    )
    with write(conn):
        return [
            candidate
            for candidate in candidates
            if conn.execute(
                sql, (now, candidate.handle, candidate.route, candidate.last_active_at)
            ).rowcount
            == 1
        ]


def require_invitation(conn: sqlite3.Connection, identifier: str) -> Invitation:
    row = conn.execute("SELECT * FROM invitations WHERE id = ?", (identifier,)).fetchone()
    if row is None:
        raise CallboardError(f"no invitation {identifier}", code="message_not_found")
    return Invitation(
        row["id"],
        row["sender"],
        row["session_id"],
        row["body"],
        row["created_at"],
        row["recipient"],
        row["ping_state"],
        row["bellhop_id"],
        row["read_at"],
        row["effective_ping"],
    )


def invitation_with_current_receipt(conn: sqlite3.Connection, item: Invitation) -> Invitation:
    row = conn.execute(
        "SELECT recipient, ping_state, bellhop_id, read_at, effective_ping"
        " FROM invitations WHERE id = ?",
        (item.id,),
    ).fetchone()
    if row is None:
        raise CallboardError(f"no invitation {item.id}", code="message_not_found")
    return replace(
        item,
        recipient=row["recipient"],
        ping_state=row["ping_state"],
        bellhop_id=row["bellhop_id"],
        read_at=row["read_at"],
        effective_ping=row["effective_ping"],
    )


def insert_invitation(conn: sqlite3.Connection, item: Invitation) -> None:
    conn.execute(
        "INSERT INTO invitations (id, sender, session_id, recipient, body, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (item.id, item.sender, item.session_id, item.recipient, item.body, item.created_at),
    )


def mark_invitation_read(conn: sqlite3.Connection, identifier: str, now: str) -> None:
    with write(conn):
        conn.execute(
            "UPDATE invitations SET read_at = ? WHERE id = ? AND read_at IS NULL",
            (now, identifier),
        )


def taken(
    handle: str, kind: ParticipantKind, previous: Participant | None, session: "Session"
) -> str | None:
    if previous is None:
        return None
    if kind == "agent" and previous.kind == "human":
        return f"handle '{handle}' is taken by a human; pick another handle"
    if kind != "human" or previous.kind != "agent" or not previous.route:
        return None
    if session.live_routes is None:
        return (
            f"handle '{handle}' is taken by agent route {previous.route}, and bellhop cannot say"
            f" whether that route still resolves ({session.unknown}); pick another handle"
        )
    if previous.route in session.live_routes:
        return (
            f"handle '{handle}' is taken by agent route {previous.route}, which bellhop still"
            " knows; pick another handle"
        )
    return None


@dataclass(frozen=True)
class Session:
    routes: tuple[str, ...] = ()
    live_routes: frozenset[str] | None = None
    unknown: str = "not checked"
    session_id: str | None = None


def join_participant(
    conn: sqlite3.Connection,
    handle: str,
    kind: ParticipantKind,
    route: str | None,
    now: str,
    session: Session = Session(),
) -> JoinOutcome:
    routes = dict.fromkeys([*([route] if route else []), *session.routes])
    with write(conn):
        previous = participant(conn, handle, include_pruned=True)
        refusal = taken(handle, kind, previous, session)
        if refusal:
            raise CallboardError(refusal, code="handle_taken")
        displaced = tuple(
            dict.fromkeys(
                other.handle
                for each in routes
                for other in participants_with_route(conn, each, include_pruned=True)
                if other.handle != handle
            )
        )
        conn.executemany(
            "UPDATE participants SET route = NULL WHERE handle = ?",
            [(other,) for other in displaced],
        )
        conn.execute(
            "INSERT INTO participants (handle, kind, route, created_at, last_active_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT (handle) DO UPDATE SET kind = excluded.kind,"
            " route = excluded.route, pruned_at = NULL,"
            " last_active_at = max(coalesce(last_active_at, created_at), excluded.last_active_at)",
            (handle, kind, route, now, now),
        )
        if session.session_id is not None:
            conn.execute(
                "UPDATE invitations SET recipient = ? WHERE session_id = ? AND recipient IS NULL",
                (handle, session.session_id),
            )
    created_at = previous.created_at if previous else now
    return JoinOutcome(Participant(handle, kind, route, created_at), previous, displaced)
