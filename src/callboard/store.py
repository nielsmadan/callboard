import fcntl
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol, cast

from callboard.errors import CallboardError
from callboard.models import (
    AuditOutcome,
    Away,
    ConfiguredAgent,
    Invitation,
    JoinOutcome,
    Message,
    Participant,
    ParticipantKind,
    Ping,
    RosterEntry,
    RunningRoutes,
    WaitingRing,
    rebinds,
    waiting_rings,
)
from callboard.paths import UnlinkedFileError, checked_directory, open_checked_file
from callboard.refs import NAME, is_opencode_session_id

BUSY_TIMEOUT_SECONDS = 30.0
FEDERATION_BUSY_SECONDS = 2.0
WAL_RETRY_SECONDS = 0.02
SIDECAR_ATTEMPTS = 5
REDACTION_SCHEMA_VERSION = 21
DELETION_SCHEMA_VERSION = 22
REDACTION_DELIVERY_SCHEMA_VERSION = 8
FEDERATION_DISPATCH_SCHEMA_VERSION = 11
REDACTION_QUEUE_SCHEMA_VERSION = 10
REDACTION_SCAN_LIMIT = 10_000
REDACTION_SCAN_BYTES = 16 * 1024 * 1024
REDACTION_PEER_LIMIT = 32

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


def has_aliases(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'conversation_aliases'"
        ).fetchone()
        is not None
    )


def has_description(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM pragma_table_info('conversations') WHERE name = 'description'"
        ).fetchone()
        is not None
    )


def has_archive(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM pragma_table_info('conversations') WHERE name = 'archived'"
        ).fetchone()
        is not None
    )


def contact_rows(
    conn: sqlite3.Connection, caller: str, *, include_archived: bool
) -> list[sqlite3.Row]:
    query = """SELECT p.handle, p.kind, p.route, p.pruned_at, other.attention,
           a.handle AS away_handle, a.ends_at AS away_ends_at,
           MAX(CASE WHEN m.sender = :caller THEN m.created_at END) AS last_sent_at,
           MAX(CASE WHEN m.sender = p.handle THEN m.created_at END) AS last_received_at,
           COUNT(DISTINCT CASE WHEN m.sender = :caller AND recipient_read.message_id IS NOT NULL
                     AND recipient_read.read_at IS NULL
                     THEN m.id END) AS unread_by_them,
           COUNT(DISTINCT CASE WHEN m.sender = p.handle AND caller_read.message_id IS NOT NULL
                     AND caller_read.read_at IS NULL
                     THEN m.id END) AS unread_by_me
           FROM conversations c
           JOIN members own ON own.conversation_id = c.id AND own.handle = :caller
           JOIN members other ON other.conversation_id = c.id AND other.handle != :caller
           JOIN participants p ON p.handle = other.handle
           LEFT JOIN away a ON a.handle = p.handle
           LEFT JOIN messages m ON m.conversation_id = c.id
           LEFT JOIN receipts recipient_read ON recipient_read.message_id = m.id
                 AND recipient_read.recipient = p.handle
           LEFT JOIN receipts caller_read ON caller_read.message_id = m.id
                 AND caller_read.recipient = :caller
           WHERE c.kind = 'dm' AND (:include_archived OR c.archived = 0)
           GROUP BY p.handle ORDER BY MAX(m.created_at) DESC, p.handle"""
    version = schema_version(conn)
    archive_schema, attention_schema, away_schema = 16, 17, 18
    if version < away_schema:
        query = query.replace(
            "a.handle AS away_handle, a.ends_at AS away_ends_at",
            "NULL AS away_handle, NULL AS away_ends_at",
        )
        query = query.replace("LEFT JOIN away a ON a.handle = p.handle", "")
    if version < attention_schema:
        query = query.replace("other.attention", "NULL AS attention")
    if version < archive_schema:
        query = query.replace("AND (:include_archived OR c.archived = 0)", "")
    return conn.execute(query, {"caller": caller, "include_archived": include_archived}).fetchall()


def contacts_schema_usable(conn: sqlite3.Connection) -> bool:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(participants)")}
    identity_schema = 6
    return schema_version(conn) >= identity_schema and {"pruned_at", "peer"} <= columns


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


def screening_refusal(conn: sqlite3.Connection, attempt_id: str) -> str | None:
    row = conn.execute(
        "SELECT action, error_code FROM screening_audit WHERE attempt_id = ?", (attempt_id,)
    ).fetchone()
    if row is None:
        return None
    if row["action"] == "reject":
        return "screening_rejected"
    if row["action"] == "error" and row["error_code"] == "screening_input_too_large":
        return "screening_input_too_large"
    return None


SCHEMA_V6: tuple[str, ...] = (
    """ALTER TABLE participants ADD COLUMN peer TEXT CHECK (
  (peer IS NULL AND instr(handle, '/') = 0) OR
  (peer IS NOT NULL AND route IS NULL AND instr(handle, '/') = length(peer) + 1
    AND substr(handle, 1, length(peer)) = peer
    AND instr(substr(handle, length(peer) + 2), '/') = 0)
)""",
    """CREATE TABLE peer_directory (
  peer TEXT PRIMARY KEY,
  last_refresh TEXT NOT NULL
)""",
    """CREATE TABLE peer_roster (
  peer TEXT NOT NULL REFERENCES peer_directory (peer),
  handle TEXT NOT NULL REFERENCES participants (handle),
  PRIMARY KEY (peer, handle)
)""",
    "CREATE INDEX participants_peer ON participants (peer)",
    "CREATE INDEX peer_roster_handle ON peer_roster (handle)",
    "CREATE INDEX conversations_created_by ON conversations (created_by)",
    "CREATE INDEX members_handle ON members (handle)",
    "CREATE INDEX messages_sender ON messages (sender)",
    "CREATE INDEX mentions_handle ON mentions (handle)",
)

SCHEMA_V7: tuple[str, ...] = (
    """CREATE TABLE peer_refresh (
  peer TEXT PRIMARY KEY,
  started INTEGER NOT NULL CHECK (started >= 1),
  applied INTEGER NOT NULL CHECK (applied BETWEEN 0 AND started)
)""",
)

SCHEMA_V8: tuple[str, ...] = (
    """CREATE TABLE message_origins (
  machine TEXT NOT NULL,
  wire_id TEXT NOT NULL,
  message_id TEXT NOT NULL UNIQUE REFERENCES messages (id) ON DELETE CASCADE,
  fingerprint TEXT NOT NULL,
  relay_peer TEXT,
  PRIMARY KEY (machine, wire_id)
)""",
    """CREATE TABLE federation_deliveries (
  message_id TEXT NOT NULL,
  recipient TEXT NOT NULL,
  peer TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued', 'received', 'failed')),
  error TEXT CHECK ((state = 'failed') = (error IS NOT NULL)),
  PRIMARY KEY (message_id, recipient),
  FOREIGN KEY (message_id, recipient) REFERENCES receipts (message_id, recipient) ON DELETE CASCADE
)""",
    """CREATE TABLE federation_outbox (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  peer TEXT NOT NULL,
  operation TEXT NOT NULL,
  payload TEXT NOT NULL,
  deferrals INTEGER NOT NULL DEFAULT 0 CHECK (deferrals >= 0),
  message_id TEXT,
  recipient TEXT,
  CHECK ((message_id IS NULL) = (recipient IS NULL)),
  FOREIGN KEY (message_id, recipient)
    REFERENCES federation_deliveries (message_id, recipient) ON DELETE CASCADE
)""",
    "CREATE INDEX federation_outbox_peer ON federation_outbox (peer, deferrals, seq)",
    "CREATE INDEX federation_outbox_delivery ON federation_outbox (message_id, recipient)",
    (
        "CREATE INDEX receipts_pending_ring ON receipts (message_id, recipient)"
        " WHERE ping != 'none' AND ping_state = 'pending' AND bellhop_id IS NULL"
    ),
)

SCHEMA_V9: tuple[str, ...] = (
    "ALTER TABLE receipts ADD COLUMN bellhop_submitted_at TEXT",
    "ALTER TABLE receipts ADD COLUMN remote_ring_deferrals INTEGER NOT NULL DEFAULT 0",
)

SCHEMA_V10: tuple[str, ...] = (
    """CREATE TABLE group_instances (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations (id),
  home TEXT NOT NULL,
  name TEXT NOT NULL,
  version INTEGER NOT NULL CHECK (version > 0),
  shared INTEGER NOT NULL CHECK (shared IN (0, 1)),
  remote_open INTEGER NOT NULL CHECK (remote_open IN (0, 1) AND remote_open <= shared),
  retired INTEGER NOT NULL DEFAULT 0 CHECK (retired IN (0, 1)),
  position INTEGER NOT NULL DEFAULT 0 CHECK (position >= 0),
  UNIQUE (conversation_id, version)
)""",
    """CREATE TABLE group_memberships (
  instance_id TEXT NOT NULL REFERENCES group_instances (id),
  handle TEXT NOT NULL REFERENCES participants (handle) ON DELETE CASCADE,
  revision INTEGER NOT NULL CHECK (revision > 0),
  active INTEGER NOT NULL CHECK (active IN (0, 1)),
  PRIMARY KEY (instance_id, handle)
)""",
    """CREATE TABLE group_posts (
  message_id TEXT PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE,
  instance_id TEXT NOT NULL REFERENCES group_instances (id),
  position INTEGER CHECK (position > 0),
  submission TEXT CHECK (submission IN ('queued', 'received', 'failed')),
  error TEXT CHECK ((submission IS 'failed') = (error IS NOT NULL)),
  CHECK (position IS NOT NULL OR submission IS NOT NULL),
  UNIQUE (instance_id, position)
)""",
    """CREATE TABLE group_audience (
  message_id TEXT NOT NULL REFERENCES group_posts (message_id) ON DELETE CASCADE,
  handle TEXT NOT NULL REFERENCES participants (handle),
  revision INTEGER NOT NULL,
  PRIMARY KEY (message_id, handle)
)""",
    "CREATE INDEX group_audience_handle ON group_audience (handle, message_id)",
    """CREATE TABLE group_changes (
  machine TEXT NOT NULL,
  wire_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  PRIMARY KEY (machine, wire_id)
)""",
    """CREATE TABLE group_reports (
  message_id TEXT NOT NULL REFERENCES group_posts (message_id) ON DELETE CASCADE,
  reader TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued', 'received', 'failed')),
  error TEXT CHECK ((state = 'failed') = (error IS NOT NULL)),
  read_at TEXT,
  PRIMARY KEY (message_id, reader)
)""",
    "ALTER TABLE federation_outbox ADD COLUMN submission TEXT REFERENCES group_posts (message_id)",
    (
        "CREATE INDEX federation_outbox_submission ON federation_outbox (submission)"
        " WHERE submission IS NOT NULL"
    ),
)

SCHEMA_V11: tuple[str, ...] = (
    (
        "ALTER TABLE federation_deliveries ADD COLUMN dispatch TEXT"
        " CHECK (dispatch IN ('started', 'canceled'))"
    ),
    """UPDATE federation_deliveries SET dispatch = 'started'
       WHERE (message_id, recipient) IN (
         SELECT message_id, recipient FROM federation_outbox
         WHERE operation = 'group_event' AND message_id IS NOT NULL
       )""",
)


def _observer_trigger(name: str, event: str, message: str, when: str = "1") -> str:
    return f"""CREATE TRIGGER observer_{name} AFTER {event} WHEN {when} BEGIN
  INSERT INTO observer_messages (message_id) VALUES ({message})
  ON CONFLICT (message_id) DO UPDATE SET revision = excluded.revision;
END"""  # noqa: S608


_DELIVERY_CHANGED = "old.state IS NOT new.state OR old.error IS NOT new.error"

SCHEMA_V12: tuple[str, ...] = (
    """CREATE TABLE observer_messages (
  revision INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT NOT NULL UNIQUE REFERENCES messages (id) ON DELETE CASCADE
)""",
    _observer_trigger("delivery_added", "INSERT ON federation_deliveries", "new.message_id"),
    _observer_trigger(
        "delivery_changed",
        "UPDATE OF state, error ON federation_deliveries",
        "new.message_id",
        _DELIVERY_CHANGED,
    ),
    _observer_trigger("report_added", "INSERT ON group_reports", "new.message_id"),
    _observer_trigger(
        "report_changed",
        "UPDATE OF state, error ON group_reports",
        "new.message_id",
        _DELIVERY_CHANGED,
    ),
    _observer_trigger("post_added", "INSERT ON group_posts", "new.message_id"),
    _observer_trigger(
        "post_changed",
        "UPDATE OF position, submission, error ON group_posts",
        "new.message_id",
        "old.position IS NOT new.position OR old.submission IS NOT new.submission"
        " OR old.error IS NOT new.error",
    ),
    _observer_trigger(
        "parent_changed",
        "UPDATE OF parent_id ON messages",
        "new.id",
        "old.parent_id IS NOT new.parent_id",
    ),
    _observer_trigger(
        "local_audience_added",
        "INSERT ON group_audience",
        "new.message_id",
        "instr(new.handle, '/') = 0",
    ),
    "CREATE INDEX messages_local_sender ON messages (conversation_id) WHERE instr(sender, '/') = 0",
    "ALTER TABLE group_posts ADD COLUMN has_local_audience INTEGER NOT NULL DEFAULT 0",
    """UPDATE group_posts SET has_local_audience = 1 WHERE message_id IN (
        SELECT message_id FROM group_audience WHERE instr(handle, '/') = 0
    )""",
    """CREATE INDEX group_posts_local_audience ON group_posts (instance_id)
       WHERE has_local_audience = 1""",
    """CREATE TRIGGER group_post_admit_local AFTER INSERT ON group_audience
       WHEN instr(new.handle, '/') = 0 BEGIN
         UPDATE group_posts SET has_local_audience = 1 WHERE message_id = new.message_id;
       END""",
    """CREATE TRIGGER group_post_remove_local AFTER DELETE ON group_audience
       WHEN instr(old.handle, '/') = 0 BEGIN
         UPDATE group_posts SET has_local_audience = EXISTS (
           SELECT 1 FROM group_audience WHERE message_id = old.message_id AND instr(handle, '/') = 0
         ) WHERE message_id = old.message_id;
       END""",
)

SCHEMA_V13: tuple[str, ...] = (
    """ALTER TABLE participants ADD COLUMN direct_attested INTEGER NOT NULL DEFAULT 0
       CHECK (direct_attested IN (0, 1))""",
    """UPDATE participants AS p SET direct_attested = 1 WHERE p.peer IS NOT NULL AND (
         EXISTS (SELECT 1 FROM messages AS m JOIN message_origins AS o ON o.message_id = m.id
                 WHERE m.sender = p.handle AND o.machine = p.peer AND o.relay_peer = p.peer)
         OR EXISTS (SELECT 1 FROM conversations AS c
                    JOIN group_instances AS g ON g.conversation_id = c.id
                    WHERE c.created_by = p.handle AND g.home = p.peer
                      AND c.id = 'group:' || g.home || '/' || g.name)
       )""",
    "CREATE INDEX group_memberships_handle ON group_memberships (handle)",
    "CREATE INDEX participants_local_roster ON participants (handle, kind) WHERE peer IS NULL",
    """CREATE TABLE local_roster_revision (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  revision TEXT NOT NULL
)""",
    "INSERT INTO local_roster_revision (singleton, revision) VALUES (1, lower(hex(randomblob(16))))",
    """CREATE TRIGGER local_roster_added AFTER INSERT ON participants WHEN new.peer IS NULL BEGIN
         UPDATE local_roster_revision SET revision = lower(hex(randomblob(16))) WHERE singleton = 1;
       END""",
    """CREATE TRIGGER local_roster_removed AFTER DELETE ON participants WHEN old.peer IS NULL BEGIN
         UPDATE local_roster_revision SET revision = lower(hex(randomblob(16))) WHERE singleton = 1;
       END""",
    """CREATE TRIGGER local_roster_changed AFTER UPDATE OF handle, kind, peer ON participants
       WHEN (old.peer IS NULL OR new.peer IS NULL)
         AND (old.handle IS NOT new.handle OR old.kind IS NOT new.kind OR old.peer IS NOT new.peer)
       BEGIN
         UPDATE local_roster_revision SET revision = lower(hex(randomblob(16))) WHERE singleton = 1;
       END""",
    """ALTER TABLE group_instances ADD COLUMN legacy_through INTEGER NOT NULL DEFAULT 0
       CHECK (legacy_through >= 0)""",
    """CREATE TABLE group_legacy_members (
  instance_id TEXT NOT NULL REFERENCES group_instances (id),
  handle TEXT NOT NULL REFERENCES participants (handle),
  revision INTEGER NOT NULL CHECK (revision > 0),
  PRIMARY KEY (instance_id, handle)
)""",
    "CREATE INDEX group_legacy_members_handle ON group_legacy_members (handle)",
    """CREATE VIEW group_post_audience AS
       SELECT message_id, handle, revision FROM group_audience
       UNION ALL
       SELECT p.message_id, a.handle, a.revision FROM group_posts AS p
       JOIN group_instances AS i ON i.id = p.instance_id AND p.position <= i.legacy_through
       JOIN group_legacy_members AS a ON a.instance_id = i.id""",
    """CREATE TABLE federation_capacity (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  pending_count INTEGER NOT NULL,
  pending_bytes INTEGER NOT NULL,
  intake_window INTEGER NOT NULL DEFAULT 0,
  intake_count INTEGER NOT NULL DEFAULT 0,
  intake_bytes INTEGER NOT NULL DEFAULT 0
)""",
    """INSERT INTO federation_capacity (id, pending_count, pending_bytes)
       SELECT 1, count(*), coalesce(sum(length(CAST(payload AS BLOB))), 0) FROM federation_outbox""",
    """CREATE TRIGGER federation_outbox_added AFTER INSERT ON federation_outbox BEGIN
         UPDATE federation_capacity SET pending_count = pending_count + 1,
           pending_bytes = pending_bytes + length(CAST(new.payload AS BLOB)) WHERE id = 1;
       END""",
    """CREATE TRIGGER federation_outbox_removed AFTER DELETE ON federation_outbox BEGIN
         UPDATE federation_capacity SET pending_count = pending_count - 1,
           pending_bytes = pending_bytes - length(CAST(old.payload AS BLOB)) WHERE id = 1;
       END""",
    """CREATE TRIGGER federation_outbox_resized AFTER UPDATE OF payload ON federation_outbox BEGIN
         UPDATE federation_capacity SET pending_bytes =
           pending_bytes + length(CAST(new.payload AS BLOB)) - length(CAST(old.payload AS BLOB))
           WHERE id = 1;
       END""",
    """CREATE INDEX federation_outbox_receipts ON federation_outbox (peer, deferrals, seq)
       WHERE operation IN ('read_ack', 'group_read', 'group_report')""",
    """CREATE INDEX federation_outbox_messages ON federation_outbox (peer, deferrals, seq)
       WHERE operation NOT IN ('read_ack', 'group_read', 'group_report')""",
    """CREATE INDEX federation_pending_grant ON federation_outbox (
         peer, json_extract(payload, '$.group.id'), json_extract(payload, '$.recipient'),
         json_extract(payload, '$.revision')
       ) WHERE operation = 'group_membership' AND json_extract(payload, '$.active') = 1""",
    """CREATE INDEX receipts_remote_ring ON receipts (remote_ring_deferrals)
       WHERE ping != 'none' AND ping_state = 'pending' AND bellhop_id IS NULL AND read_at IS NULL""",
)

SCHEMA_V14: tuple[str, ...] = (
    "ALTER TABLE federation_outbox ADD COLUMN relay INTEGER NOT NULL DEFAULT 0 CHECK (relay IN (0, 1))",
    "ALTER TABLE federation_capacity ADD COLUMN relay_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE federation_capacity ADD COLUMN relay_bytes INTEGER NOT NULL DEFAULT 0",
    "DROP TRIGGER federation_outbox_added",
    "DROP TRIGGER federation_outbox_removed",
    "DROP TRIGGER federation_outbox_resized",
    """CREATE TRIGGER federation_outbox_added AFTER INSERT ON federation_outbox BEGIN
         UPDATE federation_capacity SET pending_count = pending_count + 1,
           pending_bytes = pending_bytes + length(CAST(new.payload AS BLOB)),
           relay_count = relay_count + new.relay,
           relay_bytes = relay_bytes + new.relay * length(CAST(new.payload AS BLOB))
         WHERE id = 1;
       END""",
    """CREATE TRIGGER federation_outbox_removed AFTER DELETE ON federation_outbox BEGIN
         UPDATE federation_capacity SET pending_count = pending_count - 1,
           pending_bytes = pending_bytes - length(CAST(old.payload AS BLOB)),
           relay_count = relay_count - old.relay,
           relay_bytes = relay_bytes - old.relay * length(CAST(old.payload AS BLOB))
         WHERE id = 1;
       END""",
    """CREATE TRIGGER federation_outbox_resized AFTER UPDATE OF payload, relay ON federation_outbox BEGIN
         UPDATE federation_capacity SET pending_bytes =
           pending_bytes + length(CAST(new.payload AS BLOB)) - length(CAST(old.payload AS BLOB)),
           relay_count = relay_count + new.relay - old.relay,
           relay_bytes = relay_bytes + new.relay * length(CAST(new.payload AS BLOB))
             - old.relay * length(CAST(old.payload AS BLOB))
         WHERE id = 1;
       END""",
    "DROP INDEX federation_pending_grant",
    """CREATE INDEX federation_pending_membership ON federation_outbox (
         peer, json_extract(payload, '$.group.id'), json_extract(payload, '$.recipient'),
         json_extract(payload, '$.active'), json_extract(payload, '$.revision')
       ) WHERE operation = 'group_membership'""",
    """CREATE INDEX group_active_members ON group_memberships (instance_id, handle) WHERE active""",
    """CREATE TABLE group_revocations (
         instance_id TEXT NOT NULL REFERENCES group_instances (id) ON DELETE CASCADE,
         handle TEXT NOT NULL,
         revision INTEGER NOT NULL CHECK (revision > 0),
         PRIMARY KEY (instance_id, handle)
       )""",
)

SCHEMA_V15: tuple[str, ...] = (
    """CREATE TRIGGER local_roster_pruning AFTER UPDATE OF pruned_at ON participants
       WHEN new.peer IS NULL AND (old.pruned_at IS NULL) != (new.pruned_at IS NULL) BEGIN
         UPDATE local_roster_revision SET revision = lower(hex(randomblob(16))) WHERE singleton = 1;
       END""",
)

SCHEMA_V16: tuple[str, ...] = (
    (
        "ALTER TABLE conversations ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
        " CHECK (archived IN (0, 1))"
    ),
)

SCHEMA_V17: tuple[str, ...] = (
    "ALTER TABLE conversations ADD COLUMN description TEXT",
    (
        "ALTER TABLE members ADD COLUMN attention TEXT"
        " CHECK (attention IN ('all', 'mentions', 'mute'))"
    ),
    """CREATE TABLE conversation_aliases (
  alias TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations (id)
)""",
    "CREATE INDEX conversation_aliases_target ON conversation_aliases (conversation_id)",
    "CREATE INDEX messages_parent ON messages (parent_id)",
)

SCHEMA_V18: tuple[str, ...] = (
    """CREATE TABLE away (
  handle TEXT PRIMARY KEY REFERENCES participants (handle),
  note TEXT,
  ends_at TEXT,
  started_at TEXT NOT NULL
)""",
)
SCHEMA_V19: tuple[str, ...] = (
    "ALTER TABLE messages ADD COLUMN thread_id TEXT REFERENCES messages (id)",
    "CREATE INDEX messages_thread ON messages (thread_id, seq) WHERE thread_id IS NOT NULL",
    """CREATE TABLE thread_follows (
  thread_id TEXT NOT NULL REFERENCES messages (id),
  handle TEXT NOT NULL REFERENCES participants (handle),
  follows INTEGER NOT NULL CHECK (follows IN (0, 1)),
  PRIMARY KEY (thread_id, handle)
)""",
    "CREATE INDEX thread_follows_handle ON thread_follows (handle)",
)

SCHEMA_V20: tuple[str, ...] = (
    "CREATE TABLE binding_guard (handle TEXT PRIMARY KEY, revision INTEGER NOT NULL, native_route TEXT)",
    "INSERT INTO binding_guard (handle, revision) SELECT handle, 0 FROM participants WHERE peer IS NULL",
    """CREATE TRIGGER binding_guard_insert AFTER INSERT ON participants
    WHEN NEW.peer IS NULL BEGIN
      INSERT INTO binding_guard (handle, revision, native_route) VALUES (NEW.handle, 1, NULL)
      ON CONFLICT (handle) DO UPDATE SET revision = revision + 1, native_route = NULL;
    END""",
    """CREATE TRIGGER binding_guard_update AFTER UPDATE OF kind, route, pruned_at ON participants
    WHEN OLD.peer IS NULL AND NEW.peer IS NULL AND OLD.handle IS NEW.handle AND
      (OLD.kind IS NOT NEW.kind OR OLD.route IS NOT NEW.route OR OLD.pruned_at IS NOT NEW.pruned_at) BEGIN
      INSERT INTO binding_guard (handle, revision, native_route) VALUES (NEW.handle, 1, NULL)
      ON CONFLICT (handle) DO UPDATE SET revision = revision + 1, native_route = NULL;
    END""",
    """CREATE TRIGGER binding_guard_delete AFTER DELETE ON participants
    WHEN OLD.peer IS NULL BEGIN
      INSERT INTO binding_guard (handle, revision, native_route) VALUES (OLD.handle, 1, NULL)
      ON CONFLICT (handle) DO UPDATE SET revision = revision + 1, native_route = NULL;
    END""",
    """CREATE TRIGGER binding_guard_move_old AFTER UPDATE OF handle, peer ON participants
    WHEN OLD.peer IS NULL AND (OLD.handle IS NOT NEW.handle OR NEW.peer IS NOT NULL) BEGIN
      INSERT INTO binding_guard (handle, revision, native_route) VALUES (OLD.handle, 1, NULL)
      ON CONFLICT (handle) DO UPDATE SET revision = revision + 1, native_route = NULL;
    END""",
    """CREATE TRIGGER binding_guard_move_new AFTER UPDATE OF handle, peer ON participants
    WHEN NEW.peer IS NULL AND (OLD.handle IS NOT NEW.handle OR OLD.peer IS NOT NULL) BEGIN
      INSERT INTO binding_guard (handle, revision, native_route) VALUES (NEW.handle, 1, NULL)
      ON CONFLICT (handle) DO UPDATE SET revision = revision + 1, native_route = NULL;
    END""",
)

SCHEMA_V21: tuple[str, ...] = (
    """CREATE TABLE message_redactions (
  message_id TEXT PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE,
  redacted_at TEXT NOT NULL,
  queued_canceled INTEGER NOT NULL CHECK (queued_canceled >= 0),
  peer_locations TEXT NOT NULL,
  peer_locations_truncated INTEGER NOT NULL CHECK (peer_locations_truncated IN (0, 1)),
  peer_locations_unknown INTEGER NOT NULL CHECK (peer_locations_unknown >= 0),
  unconfirmed_notifications INTEGER NOT NULL CHECK (unconfirmed_notifications >= 0)
)""",
)

SCHEMA_V22: tuple[str, ...] = (
    "ALTER TABLE messages ADD COLUMN deleted_at TEXT",
    "ALTER TABLE messages ADD COLUMN sender_route TEXT",
    "ALTER TABLE receipts ADD COLUMN holder_route TEXT",
    "ALTER TABLE receipts ADD COLUMN tombstone_read INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE message_deletions (
  message_id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  deleted_by TEXT,
  authority TEXT NOT NULL CHECK (authority IN ('sender', 'local_operator')),
  observed_handle TEXT,
  deleted_at TEXT NOT NULL,
  reason TEXT NOT NULL,
  queued_canceled INTEGER NOT NULL CHECK (queued_canceled >= 0),
  queued_unidentified INTEGER NOT NULL CHECK (queued_unidentified >= 0),
  peer_locations TEXT NOT NULL,
  peer_locations_complete INTEGER NOT NULL CHECK (peer_locations_complete IN (0, 1)),
  CHECK ((authority = 'sender') = (deleted_by IS NOT NULL))
)""",
    """CREATE TRIGGER message_deletions_keep BEFORE DELETE ON message_deletions BEGIN
         SELECT RAISE(ABORT, 'deletion records are permanent');
       END""",
    """CREATE TRIGGER message_deletions_fixed BEFORE UPDATE ON message_deletions BEGIN
         SELECT RAISE(ABORT, 'deletion records are permanent');
       END""",
    """CREATE TABLE deletion_recipients (
  message_id TEXT NOT NULL REFERENCES message_deletions (message_id),
  recipient TEXT NOT NULL,
  evidence TEXT NOT NULL CHECK (evidence IN ('known', 'uncertain', 'none', 'author')),
  detail TEXT NOT NULL,
  holder_route TEXT,
  bellhop_copy TEXT,
  notice TEXT CHECK (notice IN ('pending', 'stored', 'refused', 'skipped', 'uncertain')),
  notice_detail TEXT,
  notice_bellhop_id TEXT,
  checked_at TEXT,
  PRIMARY KEY (message_id, recipient),
  CHECK ((evidence IN ('known', 'author')) = (notice IS NOT NULL))
)""",
    """CREATE INDEX deletion_recipients_open ON deletion_recipients (message_id)
       WHERE notice IN ('pending', 'uncertain')""",
    """CREATE INDEX deletion_recipients_unsettled ON deletion_recipients (checked_at)
       WHERE evidence = 'uncertain' AND bellhop_copy IS NOT NULL""",
    """CREATE TRIGGER deletion_late_copy AFTER UPDATE OF bellhop_id ON receipts
       WHEN new.inline = 1 AND new.bellhop_id IS NOT old.bellhop_id BEGIN
         UPDATE deletion_recipients SET bellhop_copy = new.bellhop_id,
           holder_route = new.holder_route
         WHERE message_id = new.message_id AND recipient = new.recipient;
       END""",
    """CREATE TRIGGER deletion_late_evidence AFTER UPDATE OF ping_state ON receipts
       WHEN new.inline = 1 AND new.bellhop_id IS NOT NULL
         AND new.ping_state IN ('confirmed', 'read') AND old.ping_state IS NOT new.ping_state BEGIN
         UPDATE deletion_recipients SET evidence = 'known', detail = 'inline_ring_late',
           holder_route = new.holder_route, notice = 'pending'
         WHERE message_id = new.message_id AND recipient = new.recipient AND evidence != 'known';
       END""",
    _observer_trigger(
        "message_deleted",
        "UPDATE OF deleted_at ON messages",
        "new.id",
        "old.deleted_at IS NOT new.deleted_at",
    ),
    """UPDATE federation_deliveries SET dispatch = 'started'
       WHERE state = 'queued' AND dispatch IS NULL AND (message_id, recipient) IN (
         SELECT message_id, recipient FROM federation_outbox
         WHERE operation = 'deliver_dm' AND message_id IS NOT NULL
       )""",
)

SCHEMA_V23: tuple[str, ...] = (
    (
        "ALTER TABLE group_instances ADD COLUMN metadata_revision INTEGER NOT NULL DEFAULT 0"
        " CHECK (metadata_revision >= 0)"
    ),
    """CREATE INDEX federation_pending_metadata ON federation_outbox (
         peer, json_extract(payload, '$.group.id')
       ) WHERE operation = 'group_metadata'""",
    """CREATE INDEX federation_pending_edit ON federation_outbox (
         peer, json_extract(payload, '$.group.id'), seq
       ) WHERE operation = 'group_edit'""",
)


MIGRATIONS: tuple[tuple[str, ...], ...] = (
    SCHEMA_V1,
    SCHEMA_V2,
    SCHEMA_V3,
    SCHEMA_V4,
    SCHEMA_V5,
    SCHEMA_V6,
    SCHEMA_V7,
    SCHEMA_V8,
    SCHEMA_V9,
    SCHEMA_V10,
    SCHEMA_V11,
    SCHEMA_V12,
    SCHEMA_V13,
    SCHEMA_V14,
    SCHEMA_V15,
    SCHEMA_V16,
    SCHEMA_V17,
    SCHEMA_V18,
    SCHEMA_V19,
    SCHEMA_V20,
    SCHEMA_V21,
    SCHEMA_V22,
    SCHEMA_V23,
)


class _Executes(Protocol):
    def execute(self, sql: str, /) -> object: ...


def enable_wal(
    conn: _Executes,
    *,
    busy_timeout: float = BUSY_TIMEOUT_SECONDS,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    deadline = now() + busy_timeout
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            busy = getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
            if not busy or now() >= deadline:
                raise
        sleep(WAL_RETRY_SECONDS)


def _casefold(text: object) -> str | None:
    return text.casefold() if isinstance(text, str) else None


def _add_functions(conn: sqlite3.Connection) -> None:
    conn.create_function("callboard_casefold", 1, _casefold, deterministic=True)


def connect(
    path: Path, busy_timeout: float = BUSY_TIMEOUT_SECONDS, *, check_same_thread: bool = True
) -> sqlite3.Connection:
    conn = sqlite3.connect(
        path, timeout=busy_timeout, isolation_level=None, check_same_thread=check_same_thread
    )
    try:
        enable_wal(conn, busy_timeout=busy_timeout)
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        conn.close()
        raise
    _add_functions(conn)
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
    _add_functions(conn)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def busy_at_most(conn: sqlite3.Connection, seconds: float) -> Iterator[None]:
    [previous] = conn.execute("PRAGMA busy_timeout").fetchone()
    conn.execute(f"PRAGMA busy_timeout = {min(previous, round(seconds * 1000))}")
    try:
        yield
    finally:
        conn.execute(f"PRAGMA busy_timeout = {previous}")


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
def durable_write(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    previous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
    conn.execute("PRAGMA synchronous = FULL")
    try:
        with write(conn):
            yield conn
    finally:
        conn.execute(f"PRAGMA synchronous = {previous}")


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


def _migration_state(conn: sqlite3.Connection) -> tuple[int, bool]:
    meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if meta is None:
        return 0, False
    row = conn.execute(
        """SELECT value, CASE
          WHEN CAST(value AS INTEGER) BETWEEN 4 AND 12
            AND EXISTS (SELECT 1 FROM sqlite_schema WHERE name = 'peer_directory')
            AND NOT EXISTS (SELECT 1 FROM pragma_table_info('participants') WHERE name = 'pruned_at')
          THEN 'federation'
          WHEN value = '4'
            AND EXISTS (SELECT 1 FROM sqlite_schema WHERE name = 'invitations')
            AND NOT EXISTS (SELECT 1 FROM sqlite_schema WHERE name = 'screening_audit')
            AND NOT EXISTS (SELECT 1 FROM pragma_table_info('participants') WHERE name = 'pruned_at')
            AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'invitations_schema_version')
          THEN 'invitation'
        END
        FROM meta WHERE key = 'schema_version'"""
    ).fetchone()
    if row is None:
        return 0, False
    version, lineage = row
    if lineage == "federation":
        return int(version) + 2, True
    if lineage == "invitation":
        return 3, False
    return int(version), False


def schema_version(conn: sqlite3.Connection) -> int:
    return _migration_state(conn)[0]


def _apply_statements(conn: sqlite3.Connection, version: int, statements: Sequence[str]) -> None:
    for statement in statements:
        conn.execute(statement)
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (str(version),),
    )


def _apply(conn: sqlite3.Connection, version: int, statements: Sequence[str]) -> None:
    with write(conn):
        if schema_version(conn) >= version:
            return
        # Screening-only v4 stores already have the audit tables and need the activity migration.
        if statements == SCHEMA_V5 and has_screening_audit(conn):
            statements = SCHEMA_V4
        _apply_statements(conn, version, statements)


def _upgrade_federation_preview(conn: sqlite3.Connection) -> int:
    with write(conn):
        current, preview = _migration_state(conn)
        if preview:
            _apply_statements(conn, current, (*SCHEMA_V4, *SCHEMA_V5))
    return current


def too_new(current: int, supported: int) -> CallboardError:
    return CallboardError(
        f"store schema version {current} is newer than this callboard supports"
        f" ({supported}); upgrade callboard",
        code="schema_too_new",
    )


def migrate(conn: sqlite3.Connection, migrations: Sequence[Sequence[str]] = MIGRATIONS) -> None:
    current, preview = _migration_state(conn)
    if current > len(migrations):
        raise too_new(current, len(migrations))
    if preview:
        current = _upgrade_federation_preview(conn)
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


def open_store(
    path: Path, *, check_same_thread: bool = True, busy_timeout: float = BUSY_TIMEOUT_SECONDS
) -> sqlite3.Connection:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _keep_private(path.parent)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        _keep_private(path)
        conn = connect(path, busy_timeout=busy_timeout, check_same_thread=check_same_thread)
    except (OSError, sqlite3.Error) as error:
        raise CallboardError(
            f"cannot open store {path}: {error}", code="store_unavailable"
        ) from error
    return _migrated(conn, path)


def open_receiver_store(path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    try:
        with checked_directory(path.parent, create=True) as directory:
            _require_private_store(directory)
            validate_store_sidecars(directory, path.name)
            flags = os.O_CREAT | os.O_RDWR
            os.close(open_checked_file(directory, path.name, flags, private=True))
            # SQLite opens named files in a directory shared with other processes of this user.
            conn = connect(path, FEDERATION_BUSY_SECONDS, check_same_thread=check_same_thread)
    except (OSError, sqlite3.Error, ValueError) as error:
        raise CallboardError(
            f"cannot open store {path}: {error}", code="store_unavailable"
        ) from error
    return _migrated(conn, path)


def _require_private_store(directory: int) -> None:
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("the store directory must be private")


def validate_store_sidecars(directory: int, name: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        _validate_sidecar(directory, name + suffix)


def _validate_sidecar(directory: int, name: str) -> None:
    # SQLite unlinks a sidecar when the last connection closes, even between our open and fstat.
    for remaining in reversed(range(SIDECAR_ATTEMPTS)):
        try:
            os.close(open_checked_file(directory, name, os.O_RDONLY, private=True))
        except FileNotFoundError:
            return
        except UnlinkedFileError:
            if not remaining:
                raise
        else:
            return


def redaction_queue(conn: sqlite3.Connection, message_id: str) -> list[int]:
    origin = conn.execute(
        "SELECT machine, wire_id FROM message_origins WHERE message_id = ?", (message_id,)
    ).fetchone()
    selected = []
    rows = conn.execute(
        "SELECT seq, operation, payload, message_id, submission FROM federation_outbox "
        "WHERE operation IN ('deliver_dm', 'group_submit', 'group_event')"
    )
    for row in rows:
        try:
            payload = json.loads(row["payload"])
            post = payload if row["operation"] == "deliver_dm" else payload["post"]
            wire = post["origin"]
            machine, wire_id = wire["machine"], wire["id"]
            if not isinstance(machine, str) or not isinstance(wire_id, str):
                raise TypeError
        except (ValueError, TypeError, KeyError) as error:
            raise CallboardError(
                "cannot inspect queued message payload", code="store_unavailable"
            ) from error
        if origin is None and row["message_id"] is None and row["submission"] is None:
            mapped = conn.execute(
                "SELECT message_id FROM message_origins WHERE machine = ? AND wire_id = ?",
                (machine, wire_id),
            ).fetchone()
            if mapped is None:
                raise CallboardError(
                    "cannot identify an unlinked queued message", code="store_unavailable"
                )
        if (
            row["message_id"] == message_id
            or row["submission"] == message_id
            or (origin is not None and (machine, wire_id) == (origin["machine"], origin["wire_id"]))
        ):
            selected.append(row["seq"])
    return selected


def contains_text(value: object, needle: str) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and needle in item:
            return True
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
    return False


def has_deletions(conn: sqlite3.Connection) -> bool:
    return schema_version(conn) >= DELETION_SCHEMA_VERSION


def message_peers(
    conn: sqlite3.Connection, message_id: str, version: int, selected: Sequence[int], body: str
) -> tuple[list[str], bool, int]:
    candidates: list[object] = []
    truncated = False
    limit = REDACTION_PEER_LIMIT + 1
    if version >= REDACTION_DELIVERY_SCHEMA_VERSION:
        queries = [
            (
                "SELECT DISTINCT peer FROM federation_deliveries WHERE message_id = ? LIMIT ?",
                (message_id, limit),
            ),
            (
                "SELECT relay_peer FROM message_origins WHERE message_id = ? AND relay_peer IS NOT NULL LIMIT ?",
                (message_id, limit),
            ),
            (
                (
                    "SELECT o.machine FROM message_origins AS o "
                    "LEFT JOIN meta AS local ON local.key = 'federation_machine' "
                    "WHERE o.message_id = ? AND (local.value IS NULL OR o.machine != local.value) LIMIT ?"
                ),
                (message_id, limit),
            ),
        ]
        if version >= REDACTION_QUEUE_SCHEMA_VERSION:
            queries.extend(
                [
                    (
                        "SELECT DISTINCT g.home FROM group_posts AS p JOIN group_instances AS g ON g.id = p.instance_id WHERE p.message_id = ? AND p.submission IS NOT NULL LIMIT ?",
                        (message_id, limit),
                    ),
                    (
                        "SELECT DISTINCT substr(reader, 1, instr(reader, '/') - 1) FROM group_reports WHERE message_id = ? AND instr(reader, '/') > 0 LIMIT ?",
                        (message_id, limit),
                    ),
                    (
                        "SELECT DISTINCT peer FROM federation_outbox WHERE seq IN (SELECT value FROM json_each(?)) LIMIT ?",
                        (json.dumps(list(selected)), limit),
                    ),
                ]
            )
        for query, params in queries:
            found = conn.execute(query, params).fetchall()
            truncated = truncated or len(found) > REDACTION_PEER_LIMIT
            candidates.extend(row[0] for row in found[:REDACTION_PEER_LIMIT])
    valid: set[str] = set()
    unknown = 0
    for candidate in set(candidates):
        if (
            isinstance(candidate, str)
            and NAME.fullmatch(candidate)
            and body
            and body not in candidate
        ):
            valid.add(candidate)
        else:
            unknown += 1
    truncated = truncated or len(valid) > REDACTION_PEER_LIMIT
    peers = sorted(valid)[:REDACTION_PEER_LIMIT]
    if body and (body in json.dumps(peers) or body in ",".join(peers)):
        unknown += len(peers)
        peers = []
    return peers, truncated, unknown


def _refuse_deleted(conn: sqlite3.Connection, version: int, message_id: str) -> None:
    if version < DELETION_SCHEMA_VERSION:
        return
    row = conn.execute("SELECT deleted_at FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is not None and row["deleted_at"] is not None:
        raise CallboardError(
            f"{message_id} was deleted; its original text is not available to redact",
            code="message_deleted",
        )


def redaction_inventory(
    conn: sqlite3.Connection,
    message_id: str,
    *,
    selected_ids: Sequence[int] | None = None,
    body: str | None = None,
) -> dict[str, object]:
    if body is None:
        message_row = conn.execute(
            "SELECT body FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if message_row is None:
            raise CallboardError("message not found", code="message_not_found")
        body = message_row["body"]
    version = schema_version(conn)
    _refuse_deleted(conn, version, message_id)
    selected = (
        (list(selected_ids) if selected_ids is not None else redaction_queue(conn, message_id))
        if version >= REDACTION_QUEUE_SCHEMA_VERSION
        else None
    )
    queued = len(selected) if selected is not None else None
    attachments = conn.execute(
        "SELECT count(*) FROM attachments WHERE message_id = ?", (message_id,)
    ).fetchone()[0]
    notifications = conn.execute(
        "SELECT count(*) FROM receipts WHERE message_id = ? AND bellhop_id IS NOT NULL",
        (message_id,),
    ).fetchone()[0]
    in_flight = conn.execute(
        "SELECT count(*) FROM receipts WHERE message_id = ? AND ping_state = 'sending'",
        (message_id,),
    ).fetchone()[0]
    pending = conn.execute(
        "SELECT count(*) FROM receipts WHERE message_id = ? AND ping != 'none' "
        "AND ping_state = 'pending' AND bellhop_id IS NULL",
        (message_id,),
    ).fetchone()[0]
    unconfirmed_notifications = conn.execute(
        "SELECT count(*) FROM receipts WHERE message_id = ? AND ping != 'none' AND bellhop_id IS NULL",
        (message_id,),
    ).fetchone()[0]
    delivered = (
        conn.execute(
            "SELECT count(*) FROM federation_deliveries WHERE message_id = ? AND state = 'received'",
            (message_id,),
        ).fetchone()[0]
        if version >= REDACTION_DELIVERY_SCHEMA_VERSION
        else None
    )
    failed = (
        conn.execute(
            "SELECT count(*) FROM federation_deliveries WHERE message_id = ? AND state = 'failed'",
            (message_id,),
        ).fetchone()[0]
        if version >= REDACTION_DELIVERY_SCHEMA_VERSION
        else None
    )
    unconfirmed = (
        conn.execute(
            "SELECT count(*) FROM federation_deliveries WHERE message_id = ? "
            "AND dispatch IN ('started', 'canceled')",
            (message_id,),
        ).fetchone()[0]
        if version >= FEDERATION_DISPATCH_SCHEMA_VERSION
        else None
    )
    submissions = (
        conn.execute(
            "SELECT count(*) FROM group_posts WHERE message_id = ? AND submission = 'received'",
            (message_id,),
        ).fetchone()[0]
        if version >= REDACTION_QUEUE_SCHEMA_VERSION
        else None
    )
    failed_submissions = (
        conn.execute(
            "SELECT count(*) FROM group_posts WHERE message_id = ? AND submission = 'failed'",
            (message_id,),
        ).fetchone()[0]
        if version >= REDACTION_QUEUE_SCHEMA_VERSION
        else None
    )
    reports = (
        conn.execute(
            "SELECT count(*) FROM group_reports WHERE message_id = ? AND state = 'received'",
            (message_id,),
        ).fetchone()[0]
        if version >= REDACTION_QUEUE_SCHEMA_VERSION
        else None
    )
    failed_reports = (
        conn.execute(
            "SELECT count(*) FROM group_reports WHERE message_id = ? AND state = 'failed'",
            (message_id,),
        ).fetchone()[0]
        if version >= REDACTION_QUEUE_SCHEMA_VERSION
        else None
    )
    waiting = (
        conn.execute(
            """SELECT count(*) FROM federation_outbox AS q
               JOIN messages AS child ON child.id = coalesce(q.message_id, q.submission)
               LEFT JOIN federation_deliveries AS parent
                 ON parent.message_id = child.parent_id AND parent.recipient = q.recipient
               LEFT JOIN group_posts AS pending
                 ON q.submission IS NOT NULL AND pending.message_id = child.parent_id
               WHERE child.parent_id = ? AND coalesce(parent.state, pending.submission) = 'queued'""",
            (message_id,),
        ).fetchone()[0]
        if version >= REDACTION_QUEUE_SCHEMA_VERSION
        else None
    )
    audit = (
        conn.execute(
            "SELECT queued_canceled, peer_locations, peer_locations_truncated, "
            "peer_locations_unknown, unconfirmed_notifications FROM message_redactions WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        if version >= REDACTION_SCHEMA_VERSION
        else None
    )
    redacted = audit is not None
    if audit is None:
        peers, peers_truncated, unknown_peers = message_peers(
            conn, message_id, version, selected or (), body
        )
    else:
        peers = json.loads(audit["peer_locations"])
        peers_truncated = bool(audit["peer_locations_truncated"])
        unknown_peers = int(audit["peer_locations_unknown"])
    return {
        "message_count": 1,
        "queued_payloads": queued,
        "attachments": attachments,
        "recorded_notifications": notifications,
        "notifications_in_flight": in_flight,
        "pending_notifications": pending,
        "unconfirmed_notifications": unconfirmed_notifications,
        "previously_unconfirmed_notifications": audit["unconfirmed_notifications"]
        if audit is not None
        else None,
        "recorded_peer_deliveries": delivered,
        "failed_peer_deliveries": failed,
        "unconfirmed_peer_deliveries": unconfirmed,
        "accepted_peer_submissions": submissions,
        "failed_peer_submissions": failed_submissions,
        "forwarded_peer_deliveries": reports,
        "failed_peer_reports": failed_reports,
        "dependent_payloads_waiting": waiting,
        "peer_locations": peers if version >= REDACTION_DELIVERY_SCHEMA_VERSION else None,
        "peer_locations_as_of": "redaction" if audit is not None else "preview",
        "peer_locations_truncated": peers_truncated
        if version >= REDACTION_DELIVERY_SCHEMA_VERSION
        else None,
        "peer_locations_unknown": unknown_peers
        if version >= REDACTION_DELIVERY_SCHEMA_VERSION
        else None,
        "previously_canceled_payloads": audit[0] if audit is not None else None,
        "already_redacted": redacted,
        "tombstone": redacted and body == "[redacted]",
    }


def _redaction_message_rows(conn: sqlite3.Connection, message_id: str) -> tuple[list[int], bool]:
    row = conn.execute(
        "SELECT conversation_id FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None:
        raise CallboardError("message not found", code="message_not_found")
    selected: list[int] = []
    for index, found in enumerate(
        conn.execute(
            "SELECT seq FROM messages WHERE conversation_id = ? AND id != ? ORDER BY seq DESC LIMIT ?",
            (row[0], message_id, REDACTION_SCAN_LIMIT + 1),
        )
    ):
        if index == REDACTION_SCAN_LIMIT:
            return selected, True
        selected.append(found[0])
    budget = REDACTION_SCAN_LIMIT - len(selected)
    for index, found in enumerate(
        conn.execute(
            "SELECT seq FROM messages WHERE conversation_id != ? ORDER BY seq DESC LIMIT ?",
            (row[0], budget + 1),
        )
    ):
        if index == budget:
            return selected, True
        selected.append(found[0])
    return selected, False


def redaction_scan(conn: sqlite3.Connection, message_id: str, needle: str) -> tuple[int, int, bool]:
    messages = payloads = 0
    limited = False
    remaining = REDACTION_SCAN_BYTES
    encoding = conn.execute("PRAGMA encoding").fetchone()[0]
    message_rows, limited = _redaction_message_rows(conn, message_id)
    outbox_rows = conn.execute(
        "SELECT seq FROM federation_outbox ORDER BY seq DESC LIMIT ?",
        (REDACTION_SCAN_LIMIT + 1,),
    )
    for table, column, rows in (
        ("messages", "body", ((seq,) for seq in message_rows)),
        ("federation_outbox", "payload", outbox_rows),
    ):
        for index, row in enumerate(rows):
            with conn.blobopen(table, column, row[0], readonly=True) as blob:
                size = len(blob)
                if index == REDACTION_SCAN_LIMIT or size > remaining:
                    limited = True
                    break
                remaining -= size
                try:
                    value = blob.read().decode(encoding)
                    if table == "messages":
                        messages += int(needle in value)
                    else:
                        payloads += int(contains_text(json.loads(value), needle))
                except (UnicodeDecodeError, ValueError) as error:
                    raise CallboardError(
                        "cannot verify stored content", code="store_unavailable"
                    ) from error
    return messages, payloads, limited


def redact_message(
    conn: sqlite3.Connection,
    message_id: str,
    now: str,
) -> tuple[str | None, int]:
    with durable_write(conn):
        version = schema_version(conn)
        if version > len(MIGRATIONS):
            raise too_new(version, len(MIGRATIONS))
        if version == REDACTION_SCHEMA_VERSION - 1:
            _apply_statements(conn, REDACTION_SCHEMA_VERSION, SCHEMA_V21)
        elif version < REDACTION_SCHEMA_VERSION:
            raise CallboardError(
                "store requires an upgrade before redaction", code="store_unavailable"
            )
        row = conn.execute("SELECT body FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row is None:
            raise CallboardError("message not found", code="message_not_found")
        if conn.execute(
            "SELECT 1 FROM message_redactions WHERE message_id = ?", (message_id,)
        ).fetchone():
            return None, 0
        selected = redaction_queue(conn, message_id)
        inventory = redaction_inventory(conn, message_id, selected_ids=selected, body=row["body"])
        conn.execute("UPDATE messages SET body = '[redacted]' WHERE id = ?", (message_id,))
        conn.executemany(
            "DELETE FROM federation_outbox WHERE seq = ?", ((seq,) for seq in selected)
        )
        conn.execute(
            "INSERT INTO message_redactions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                now,
                len(selected),
                json.dumps(inventory["peer_locations"]),
                int(bool(inventory["peer_locations_truncated"])),
                cast(int, inventory["peer_locations_unknown"]),
                cast(int, inventory["unconfirmed_notifications"]),
            ),
        )
        return str(row["body"]), len(selected)


@contextmanager
def _federation_lock(directory: int, name: str) -> Iterator[bool]:
    try:
        fd = open_checked_file(directory, name, os.O_CREAT | os.O_RDWR, private=True)
    except OSError as error:
        raise CallboardError(
            f"cannot open federation lock {name}: {error}", code="store_unavailable"
        ) from error
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        except OSError as error:
            raise CallboardError(
                f"cannot acquire federation lock {name}: {error}", code="store_unavailable"
            ) from error
        else:
            yield True
    finally:
        os.close(fd)


@contextmanager
def _checked_federation_lock(path: Path, name: str, *, create: bool = False) -> Iterator[bool]:
    with checked_directory(path.parent, create=create) as directory:
        _require_private_store(directory)
        with _federation_lock(directory, name) as acquired:
            yield acquired


@contextmanager
def worker_lock(path: Path) -> Iterator[bool]:
    with _checked_federation_lock(path, f"{path.name}.worker", create=True) as acquired:
        yield acquired


@contextmanager
def outbox_lock(path: Path, peer: str, *, checked: bool = False) -> Iterator[bool]:
    name = f"{path.name}.outbox-{peer}"
    if checked:
        with _checked_federation_lock(path, name) as acquired:
            yield acquired
        return
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as error:
        raise CallboardError(
            f"cannot open the federation outbox lock: {error}", code="store_unavailable"
        ) from error
    try:
        with _federation_lock(directory, name) as acquired:
            yield acquired
    finally:
        os.close(directory)


def _migrated(conn: sqlite3.Connection, path: Path) -> sqlite3.Connection:
    try:
        migrate(conn)
        migrate_invitations(conn)
    except (sqlite3.Error, ValueError) as error:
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


def failed_receipts(conn: sqlite3.Connection) -> list[dict[str, object]]:
    rows = conn.execute(
        "SELECT r.message_id, r.recipient, r.ping_state, r.bellhop_id FROM receipts r "
        "JOIN participants p ON p.handle = r.recipient "
        "WHERE r.ping_state = 'failed' AND p.kind = 'agent' "
        "AND p.peer IS NULL "
        "ORDER BY r.message_id, r.recipient"
    ).fetchall()
    return [dict(row) for row in rows]


def participants(conn: sqlite3.Connection) -> list[Participant]:
    with nullcontext() if conn.in_transaction else read_transaction(conn):
        query = (
            "SELECT * FROM participants WHERE instr(handle, '/') = 0 AND pruned_at IS NULL"
            " ORDER BY handle"
            if _has_participant_activity(conn)
            else (
                "SELECT *, NULL AS pruned_at FROM participants WHERE instr(handle, '/') = 0"
                " ORDER BY handle"
            )
        )
        rows = conn.execute(query).fetchall()
    return [_participant(row) for row in rows]


def participants_with_route(
    conn: sqlite3.Connection, route: str, *, include_pruned: bool = False
) -> list[Participant]:
    rows = conn.execute(
        "SELECT * FROM participants WHERE route = ? AND peer IS NULL"
        " AND (pruned_at IS NULL OR ?) ORDER BY handle",
        (route, include_pruned),
    )
    return [_participant(row) for row in rows]


def running_agents(
    conn: sqlite3.Connection, handles: Sequence[str], routes: RunningRoutes | None
) -> frozenset[str]:
    rows = conn.execute(
        "SELECT handle, peer, route FROM participants WHERE kind = 'agent'"
        " AND handle IN (SELECT value FROM json_each(:handles))"
        " AND (peer IS NOT NULL OR route IS NOT NULL)",
        {"handles": json.dumps(list(handles))},
    ).fetchall()
    if routes is None:
        return frozenset(row["handle"] for row in rows)
    exact = exact_opencode_handles(conn, [row["handle"] for row in rows if row["peer"] is None])
    return frozenset(
        row["handle"]
        for row in rows
        if row["peer"] is not None
        or (
            row["route"] in routes.exact_opencode
            if row["handle"] in exact
            else row["route"] in routes.routes
        )
    )


def record_agent_activity(conn: sqlite3.Connection, handle: str, now: str) -> bool:
    with write(conn):
        updated = conn.execute(
            "UPDATE participants SET last_active_at = max(coalesce(last_active_at, created_at), ?)"
            " WHERE handle = ? AND kind = 'agent' AND pruned_at IS NULL AND peer IS NULL",
            (now, handle),
        )
    return updated.rowcount == 1


@dataclass(frozen=True)
class PruneCandidate:
    handle: str
    route: str | None
    last_active_at: str


def _has_schema_object(conn: sqlite3.Connection, kind: Literal["table", "view"], name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = ? AND name = ?", (kind, name)
        ).fetchone()
        is not None
    )


_UNREAD_RECEIPTS_LEGACY = (
    "EXISTS ("
    "SELECT 1 FROM receipts AS r"
    " JOIN messages AS m ON m.id = r.message_id"
    " JOIN members AS mem"
    " ON mem.conversation_id = m.conversation_id AND mem.handle = p.handle"
    " WHERE r.recipient = p.handle AND r.read_at IS NULL)"
)

_UNREAD_RECEIPTS_CURRENT = (
    "EXISTS ("
    "SELECT 1 FROM receipts AS r"
    " JOIN messages AS m ON m.id = r.message_id"
    " LEFT JOIN group_posts AS g ON g.message_id = m.id"
    " LEFT JOIN group_instances AS i ON i.id = g.instance_id"
    " WHERE r.recipient = p.handle AND r.read_at IS NULL"
    " AND (CASE WHEN i.shared THEN EXISTS ("
    "SELECT 1 FROM group_post_audience AS ga"
    " WHERE ga.message_id = m.id AND ga.handle = p.handle"
    ") ELSE EXISTS ("
    "SELECT 1 FROM members AS mem"
    " WHERE mem.conversation_id = m.conversation_id AND mem.handle = p.handle"
    ") END))"
)

_UNREAD_RECEIPTS_GROUP_AUDIENCE = _UNREAD_RECEIPTS_CURRENT.replace(
    "group_post_audience", "group_audience"
)

_PENDING_INVITED_RECIPIENTS = (
    "SELECT DISTINCT inv.recipient FROM invitations AS inv"
    " WHERE inv.recipient IS NOT NULL"
    " AND inv.read_at IS NULL"
    " AND inv.ping_state != 'failed'"
)

_PRUNE_CANDIDATES_BASE = (
    "SELECT p.handle, p.route,"
    " coalesce(p.last_active_at, p.created_at) AS last_active_at"
    " FROM participants AS p"
    " WHERE p.kind = 'agent' AND instr(p.handle, '/') = 0 AND p.pruned_at IS NULL"
    " AND coalesce(p.last_active_at, p.created_at) <= ?"
)

_LEGACY_PRUNE_CANDIDATES_BASE = (
    _LEGACY_ACTIVITY
    + "\nSELECT p.handle, p.route, p.last_active_at FROM activity AS p"
    + " WHERE p.kind = 'agent' AND instr(p.handle, '/') = 0 AND p.last_active_at <= ?"
)

_PRUNE_UPDATE_BASE = (
    "UPDATE participants AS p SET pruned_at = ?"
    " WHERE p.handle = ? AND p.kind = 'agent' AND p.peer IS NULL AND p.pruned_at IS NULL"
    " AND p.route IS ? AND coalesce(p.last_active_at, p.created_at) = ?"
)


def _prune_unread_receipt_guard(conn: sqlite3.Connection) -> str:
    if _has_schema_object(conn, "view", "group_post_audience"):
        return _UNREAD_RECEIPTS_CURRENT
    if (
        _has_schema_object(conn, "table", "group_posts")
        and _has_schema_object(conn, "table", "group_instances")
        and _has_schema_object(conn, "table", "group_audience")
    ):
        return _UNREAD_RECEIPTS_GROUP_AUDIENCE
    return _UNREAD_RECEIPTS_LEGACY


def prune_candidates(conn: sqlite3.Connection, cutoff: str) -> list[PruneCandidate]:
    with read_transaction(conn):
        base = (
            _PRUNE_CANDIDATES_BASE
            if _has_participant_activity(conn)
            else _LEGACY_PRUNE_CANDIDATES_BASE
        )
        clause = " AND NOT " + _prune_unread_receipt_guard(conn)
        if _has_schema_object(conn, "table", "invitations"):
            clause += " AND p.handle NOT IN (" + _PENDING_INVITED_RECIPIENTS + ")"
        rows = conn.execute(base + clause + " ORDER BY p.handle", (cutoff,)).fetchall()
    return [PruneCandidate(row["handle"], row["route"], row["last_active_at"]) for row in rows]


def prune_participants(
    conn: sqlite3.Connection, candidates: Sequence[PruneCandidate], now: str
) -> list[PruneCandidate]:
    with write(conn):
        pending_invited = (
            frozenset(row[0] for row in conn.execute(_PENDING_INVITED_RECIPIENTS))
            if _has_schema_object(conn, "table", "invitations")
            else frozenset()
        )
        sql = _PRUNE_UPDATE_BASE + " AND NOT " + _prune_unread_receipt_guard(conn)
        return [
            candidate
            for candidate in candidates
            if candidate.handle not in pending_invited
            and conn.execute(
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


def mark_invitation_read(conn: sqlite3.Connection, identifier: str, now: str) -> list[WaitingRing]:
    with write(conn):
        rows = conn.execute(
            "UPDATE invitations SET read_at = ? WHERE id = ? AND read_at IS NULL"
            " RETURNING session_id, bellhop_id, ping_state",
            (now, identifier),
        ).fetchall()
    return waiting_rings(
        (identifier, row["session_id"], row["bellhop_id"], row["ping_state"]) for row in rows
    )


def addressable_participant(conn: sqlite3.Connection, handle: str) -> Participant | None:
    if "/" not in handle:
        return participant(conn, handle)
    row = conn.execute(
        """SELECT p.* FROM participants AS p WHERE p.handle = ? AND (
               p.direct_attested OR EXISTS (
                   SELECT 1 FROM peer_roster WHERE peer = p.peer AND handle = p.handle
               )
           )""",
        (handle,),
    ).fetchone()
    return None if row is None else _participant(row)


def pinned_machine(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = 'federation_machine'").fetchone()
    return None if row is None else str(row["value"])


def _checked_pin(conn: sqlite3.Connection, machine: str) -> str | None:
    if NAME.fullmatch(machine) is None:
        raise CallboardError("invalid federation machine name", code="invalid_config")
    pinned = pinned_machine(conn)
    if pinned is not None and pinned != machine:
        raise CallboardError(
            f"federation machine is pinned to '{pinned}'; configured '{machine}'",
            code="invalid_config",
        )
    return pinned


def check_machine(conn: sqlite3.Connection, machine: str) -> None:
    _checked_pin(conn, machine)


def pin_machine(conn: sqlite3.Connection, machine: str) -> None:
    if _checked_pin(conn, machine) is not None:
        return
    with nullcontext() if conn.in_transaction else write(conn):
        if _checked_pin(conn, machine) is None:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('federation_machine', ?)", (machine,)
            )


def local_roster_revision(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT revision FROM local_roster_revision WHERE singleton = 1").fetchone()
    return str(row["revision"])


def export_local_roster(
    conn: sqlite3.Connection, *, after: str = "", limit: int = -1
) -> tuple[RosterEntry, ...]:
    rows = conn.execute(
        "SELECT handle, kind FROM participants INDEXED BY participants_local_roster"
        " WHERE peer IS NULL AND pruned_at IS NULL AND handle > ? ORDER BY handle LIMIT ?",
        (after, limit),
    )
    return tuple(RosterEntry(row["handle"], row["kind"]) for row in rows)


@dataclass(frozen=True)
class PeerSnapshot:
    peer: str
    last_refresh: str | None
    roster: tuple[RosterEntry, ...]


@dataclass(frozen=True)
class PeerRefresh:
    sequence: int
    has_space: bool


class PeerRosterCapacityError(Exception):
    pass


def peer_snapshot(conn: sqlite3.Connection, peer: str) -> PeerSnapshot:
    rows = conn.execute(
        """SELECT d.last_refresh, substr(p.handle, length(d.peer) + 2) AS handle, p.kind
           FROM peer_directory AS d
           LEFT JOIN peer_roster AS r ON r.peer = d.peer
           LEFT JOIN participants AS p ON p.handle = r.handle
           WHERE d.peer = ? ORDER BY p.handle""",
        (peer,),
    ).fetchall()
    refreshed_at = rows[0]["last_refresh"] if rows else None
    entries = tuple(RosterEntry(row["handle"], row["kind"]) for row in rows if row["handle"])
    return PeerSnapshot(peer, refreshed_at, entries)


def begin_peer_refresh(conn: sqlite3.Connection, peer: str) -> int:
    with write(conn):
        row = conn.execute(
            """INSERT INTO peer_refresh (peer, started, applied) VALUES (?, 1, 0)
               ON CONFLICT (peer) DO UPDATE SET started = started + 1
               RETURNING started""",
            (peer,),
        ).fetchone()
        return int(row["started"])


def replace_peer_snapshot(
    conn: sqlite3.Connection,
    peer: str,
    roster: Sequence[RosterEntry],
    refreshed_at: str,
    *,
    machine: str | None = None,
    refresh: PeerRefresh | None = None,
) -> PeerSnapshot:
    if NAME.fullmatch(peer) is None:
        raise CallboardError("invalid peer machine name", code="invalid_config")
    entries = tuple(roster)
    if any(
        not NAME.fullmatch(entry.handle) or entry.kind not in ("agent", "human")
        for entry in entries
    ) or len({entry.handle for entry in entries}) != len(entries):
        raise CallboardError("invalid peer roster", code="usage")
    handles = {f"{peer}/{entry.handle}": entry.kind for entry in entries}
    with write(conn):
        local = pinned_machine(conn) if machine is None else _checked_pin(conn, machine) or machine
        if local is None or peer == local:
            raise CallboardError(
                "peer snapshot needs a distinct pinned local machine", code="invalid_config"
            )
        if refresh is not None:
            updated = conn.execute(
                "UPDATE peer_refresh SET applied = ? WHERE peer = ? AND applied < ?",
                (refresh.sequence, peer, refresh.sequence),
            )
            if not updated.rowcount:
                return peer_snapshot(conn, peer)
        cached: dict[str, str] = {
            row["handle"]: row["kind"]
            for row in conn.execute(
                "SELECT r.handle, p.kind FROM peer_roster AS r"
                " JOIN participants AS p ON p.handle = r.handle WHERE r.peer = ?",
                (peer,),
            )
        }
        additions = [handle for handle in handles if handle not in cached]
        if additions and refresh is not None and not refresh.has_space:
            raise PeerRosterCapacityError("local store is low on space for the peer directory")
        if machine is not None:
            pin_machine(conn, machine)
        conn.execute(
            "INSERT INTO peer_directory (peer, last_refresh) VALUES (?, ?)"
            " ON CONFLICT (peer) DO UPDATE SET last_refresh = excluded.last_refresh",
            (peer, refreshed_at),
        )
        conn.executemany(
            "DELETE FROM peer_roster WHERE peer = ? AND handle = ?",
            ((peer, handle) for handle in cached if handle not in handles),
        )
        conn.executemany(
            "INSERT INTO participants (handle, kind, route, created_at, peer)"
            " VALUES (?, ?, NULL, ?, ?) ON CONFLICT (handle) DO UPDATE SET kind = excluded.kind",
            (
                (handle, kind, refreshed_at, peer)
                for handle, kind in handles.items()
                if kind != cached.get(handle)
            ),
        )
        conn.executemany(
            "INSERT INTO peer_roster (peer, handle) VALUES (?, ?)",
            ((peer, handle) for handle in additions),
        )
        conn.execute(
            """DELETE FROM participants AS p WHERE p.peer = ? AND NOT p.direct_attested
               AND NOT EXISTS (SELECT 1 FROM peer_roster WHERE peer = p.peer AND handle = p.handle)
               AND NOT EXISTS (SELECT 1 FROM conversations WHERE created_by = p.handle)
               AND NOT EXISTS (SELECT 1 FROM members WHERE handle = p.handle)
               AND NOT EXISTS (SELECT 1 FROM messages WHERE sender = p.handle)
               AND NOT EXISTS (SELECT 1 FROM receipts WHERE recipient = p.handle)
               AND NOT EXISTS (SELECT 1 FROM mentions WHERE handle = p.handle)
               AND NOT EXISTS (SELECT 1 FROM thread_follows WHERE handle = p.handle)
               AND NOT EXISTS (SELECT 1 FROM group_memberships WHERE handle = p.handle)
               AND NOT EXISTS (SELECT 1 FROM group_audience WHERE handle = p.handle)
               AND NOT EXISTS (SELECT 1 FROM group_legacy_members WHERE handle = p.handle)""",
            (peer,),
        )
    return PeerSnapshot(peer, refreshed_at, entries)


def add_peer_participant(
    conn: sqlite3.Connection,
    peer: str,
    entry: RosterEntry,
    now: str,
    *,
    directly_attested: bool = False,
) -> str:
    handle = f"{peer}/{entry.handle}"
    conn.execute(
        """INSERT INTO participants (handle, kind, route, created_at, peer, direct_attested)
           VALUES (?, ?, NULL, ?, ?, ?) ON CONFLICT (handle) DO UPDATE SET direct_attested = 1
           WHERE excluded.direct_attested AND NOT participants.direct_attested""",
        (handle, entry.kind, now, peer, int(directly_attested)),
    )
    return handle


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
class HolderMark:
    revision: int | None
    last_active_at: str | None


@dataclass(frozen=True)
class Session:
    routes: tuple[str, ...] = ()
    live_routes: frozenset[str] | None = None
    unknown: str = "not checked"
    checked_holder: HolderMark | None = None
    session_id: str | None = None
    replace_route: str | None = None
    reclaim_route: str | None = None
    reclaim_revision: int | None = None
    native_route: str | None = None
    opencode_session: bool = False
    preserve_away: bool = False


def check_route_replacement(
    handle: str,
    kind: ParticipantKind,
    route: str | None,
    binding: tuple[ParticipantKind | None, str | None],
    expected_route: str | None,
) -> None:
    previous_kind, current_route = binding
    conflict = kind == "agent" and previous_kind == "agent"
    if (expected_route is not None and expected_route != current_route) or (
        conflict and current_route is not None and current_route != route and expected_route is None
    ):
        raise route_conflict(handle, route, current_route, expected_route)


def route_conflict(
    handle: str, requested: str | None, current: str | None, expected: str | None
) -> CallboardError:
    return CallboardError(
        f"handle '{handle}' current route is {current or '-'}; report the conflict to the operator",
        code="handle_taken",
        extra={
            "handle": handle,
            "current_route": current,
            "requested_route": requested,
            "expected_route": expected,
        },
    )


def route_binding(
    conn: sqlite3.Connection, handle: str
) -> tuple[ParticipantKind | None, str | None]:
    row = conn.execute(
        "SELECT kind, route FROM participants WHERE handle = ?", (handle,)
    ).fetchone()
    return (None, None) if row is None else (row["kind"], row["route"])


def binding_guard(conn: sqlite3.Connection, handle: str) -> tuple[int | None, str | None]:
    present = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'binding_guard'"
    ).fetchone()
    if present is None:
        return None, None
    row = conn.execute(
        "SELECT revision, native_route FROM binding_guard WHERE handle = ?", (handle,)
    ).fetchone()
    return (None, None) if row is None else (row["revision"], row["native_route"])


def holder_mark(conn: sqlite3.Connection, handle: str) -> HolderMark:
    row = conn.execute(
        "SELECT coalesce(last_active_at, created_at) AS active FROM participants WHERE handle = ?",
        (handle,),
    ).fetchone()
    return HolderMark(binding_guard(conn, handle)[0], None if row is None else row["active"])


PRUNING_SCHEMA_VERSION = 4
FEDERATION_SCHEMA_VERSION = 6


def reclaim_binding_is_active(conn: sqlite3.Connection, handle: str) -> bool:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(participants)")}
    version, preview = _migration_state(conn)
    screening_v4 = version == PRUNING_SCHEMA_VERSION and has_screening_audit(conn)
    if (
        version >= PRUNING_SCHEMA_VERSION
        and "pruned_at" not in columns
        and not preview
        and not screening_v4
    ) or (version >= FEDERATION_SCHEMA_VERSION and "peer" not in columns):
        return False
    binding = route_binding(conn, handle)
    if binding[0] != "agent":
        return False
    if (
        "pruned_at" in columns
        and conn.execute(
            "SELECT pruned_at FROM participants WHERE handle = ?", (handle,)
        ).fetchone()[0]
        is not None
    ):
        return False
    return (
        "peer" not in columns
        or conn.execute("SELECT peer FROM participants WHERE handle = ?", (handle,)).fetchone()[0]
        is None
    )


def is_exact_opencode_route(conn: sqlite3.Connection, handle: str, route: str | None) -> bool:
    if route is None or not is_opencode_session_id(route):
        return False
    _, recorded = binding_guard(conn, handle)
    return recorded == route


def exact_opencode_handles(conn: sqlite3.Connection, handles: Sequence[str]) -> frozenset[str]:
    if not handles:
        return frozenset()
    present = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'binding_guard'"
    ).fetchone()
    if present is None:
        return frozenset()
    rows = conn.execute(
        "SELECT p.handle, p.route FROM participants AS p"
        " JOIN binding_guard AS bg ON bg.handle = p.handle"
        " WHERE p.handle IN (SELECT value FROM json_each(?))"
        " AND p.kind = 'agent' AND p.peer IS NULL AND p.pruned_at IS NULL"
        " AND p.route IS NOT NULL AND bg.native_route = p.route",
        (json.dumps(list(handles)),),
    ).fetchall()
    return frozenset(row["handle"] for row in rows if is_opencode_session_id(row["route"]))


def suppress_exact_opencode_holds(
    conn: sqlite3.Connection, pings: Mapping[str, Ping]
) -> dict[str, Ping]:
    held = [handle for handle, ping in pings.items() if ping == "hold"]
    exact = exact_opencode_handles(conn, held)
    if not exact:
        return dict(pings)
    return {
        handle: "none" if handle in exact and ping == "hold" else ping
        for handle, ping in pings.items()
    }


# +r.recipient selects a partial index of pending rings, not all unread history.
EXACT_OPENCODE_HOLD_ALL = (
    "SELECT r.message_id, r.recipient, p.route FROM receipts AS r"
    " JOIN messages AS m ON m.id = r.message_id"
    " JOIN participants AS p ON p.handle = +r.recipient"
    " JOIN binding_guard AS bg ON bg.handle = p.handle"
    " WHERE r.ping != 'none' AND r.ping = 'hold' AND r.ping_state = 'pending'"
    " AND r.bellhop_id IS NULL AND r.read_at IS NULL AND m.deleted_at IS NULL"
    " AND p.kind = 'agent' AND p.peer IS NULL AND p.pruned_at IS NULL"
    " AND p.route IS NOT NULL AND bg.native_route = p.route"
)

EXACT_OPENCODE_HOLD_SCOPED = (
    "SELECT r.message_id, r.recipient, p.route FROM receipts AS r"
    " JOIN messages AS m ON m.id = r.message_id"
    " JOIN participants AS p ON p.handle = r.recipient"
    " JOIN binding_guard AS bg ON bg.handle = p.handle"
    " WHERE r.ping != 'none' AND r.ping = 'hold' AND r.ping_state = 'pending'"
    " AND r.bellhop_id IS NULL AND r.read_at IS NULL AND m.deleted_at IS NULL"
    " AND p.kind = 'agent' AND p.peer IS NULL AND p.pruned_at IS NULL"
    " AND p.route IS NOT NULL AND bg.native_route = p.route"
    " AND r.message_id IN (SELECT value FROM json_each(?))"
)


def clear_exact_opencode_holds(
    conn: sqlite3.Connection,
    message_ids: Sequence[str] | None,
    *,
    recipients: Sequence[str] | None = None,
) -> None:
    if (message_ids is not None and not message_ids) or (recipients is not None and not recipients):
        return
    query = EXACT_OPENCODE_HOLD_ALL if message_ids is None else EXACT_OPENCODE_HOLD_SCOPED
    params: list[object] = [] if message_ids is None else [json.dumps(list(message_ids))]
    if recipients is not None:
        query += " AND r.recipient IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(list(recipients)))

    def held() -> list[tuple[str, str]]:
        return [
            (row["message_id"], row["recipient"])
            for row in conn.execute(query, params).fetchall()
            if is_opencode_session_id(row["route"])
        ]

    if not held():
        return
    with write(conn):
        if drop := held():
            conn.executemany(
                "UPDATE receipts SET ping = 'none', ping_state = NULL, inline = 0"
                " WHERE message_id = ? AND recipient = ?"
                " AND ping = 'hold' AND ping_state = 'pending'"
                " AND bellhop_id IS NULL AND read_at IS NULL",
                drop,
            )


def _opencode_route_conflicts(
    conn: sqlite3.Connection,
    existing_handle: str,
    existing_route: str,
    session: Session,
) -> bool:
    if not is_opencode_session_id(existing_route):
        return False
    existing_exact = is_exact_opencode_route(conn, existing_handle, existing_route)
    incoming_exact = session.native_route == existing_route
    return existing_exact != incoming_exact or (session.opencode_session and not existing_exact)


def _check_exact_opencode_join(
    conn: sqlite3.Connection,
    handle: str,
    route: str | None,
    previous: Participant | None,
    displaced_members: Sequence[Participant],
    session: Session,
) -> None:
    if (
        previous is not None
        and previous.kind == "agent"
        and previous.pruned_at is None
        and previous.route is not None
        and previous.route == route
        and session.replace_route is None
        and session.reclaim_route is None
        and _opencode_route_conflicts(conn, handle, previous.route, session)
    ):
        raise route_conflict(handle, route, previous.route, None)
    for other in displaced_members:
        if (
            other.kind == "agent"
            and other.pruned_at is None
            and other.route is not None
            and _opencode_route_conflicts(conn, other.handle, other.route, session)
        ):
            raise route_conflict(other.handle, route, other.route, None)


def claim_native_session(
    conn: sqlite3.Connection, handle: str, route: str, now: str, reserved: bool = False
) -> Participant:
    with write(conn):
        previous = participant(conn, handle, include_pruned=True)
        holders = conn.execute(
            "SELECT handle FROM participants WHERE route = ?", (route,)
        ).fetchall()
        if previous is not None or holders:
            if (
                previous is not None
                and previous.kind == "agent"
                and previous.route == route
                and previous.pruned_at is None
                and len(holders) == 1
                and holders[0]["handle"] == handle
                and (
                    not is_opencode_session_id(route)
                    or is_exact_opencode_route(conn, handle, route)
                )
            ):
                conn.execute(
                    "UPDATE binding_guard SET revision = revision + 1, native_route = ? "
                    "WHERE handle = ? AND native_route IS NOT ?",
                    (route, handle, route),
                )
                conn.execute(
                    "UPDATE participants SET last_active_at = max(coalesce(last_active_at, created_at), ?) WHERE handle = ?",
                    (now, handle),
                )
                conn.execute(
                    "UPDATE invitations SET recipient = ? WHERE session_id = ? AND recipient IS NULL",
                    (handle, route),
                )
                return previous
            raise CallboardError(
                "native session claim conflicts with an existing binding",
                code="handle_taken",
                extra={"handle": handle, "requested_route": route},
            )
        if reserved:
            raise CallboardError(f"handle '{handle}' is reserved for mentions", code="usage")
        conn.execute(
            "INSERT INTO participants (handle, kind, route, created_at, last_active_at)"
            " VALUES (?, 'agent', ?, ?, ?)",
            (handle, route, now, now),
        )
        conn.execute(
            "UPDATE binding_guard SET revision = revision + 1, native_route = ? "
            "WHERE handle = ? AND native_route IS NOT ?",
            (route, handle, route),
        )
        conn.execute(
            "UPDATE invitations SET recipient = ? WHERE session_id = ? AND recipient IS NULL",
            (handle, route),
        )
    return Participant(handle, "agent", route, now)


def _dm_route_conflict(
    conn: sqlite3.Connection, candidate: ConfiguredAgent
) -> CallboardError | None:
    routes = dict.fromkeys(
        route
        for route in (candidate.handle, candidate.session_id, *candidate.aliases)
        if route is not None
    )
    for route in routes:
        holders = [
            other.handle
            for other in participants_with_route(conn, route, include_pruned=True)
            if other.handle != candidate.handle
        ]
        if holders:
            joined = ", ".join(holders)
            return CallboardError(
                f"route '{route}' is already held by {joined}; cannot admit '{candidate.handle}'",
                code="handle_taken",
            )
    return None


def check_dm_admission(conn: sqlite3.Connection, candidate: ConfiguredAgent) -> None:
    conflict = _dm_route_conflict(conn, candidate)
    if conflict is not None:
        raise conflict


def admit_dm_participant(
    conn: sqlite3.Connection,
    candidate: ConfiguredAgent,
    now: str,
    *,
    reserved: bool = False,
) -> None:
    if NAME.fullmatch(candidate.handle) is None:
        raise CallboardError("direct admission requires a local handle", code="usage")
    if reserved:
        raise CallboardError(f"no participant '{candidate.handle}'", code="unknown_handle")
    current = participant(conn, candidate.handle, include_pruned=True)
    if current is not None:
        if current.pruned_at is not None:
            raise CallboardError(f"no participant '{candidate.handle}'", code="unknown_handle")
        if current.kind != "agent":
            raise CallboardError(
                f"handle '{candidate.handle}' is taken by a human; cannot admit configured agent",
                code="handle_taken",
            )
        if current.route != candidate.handle or is_exact_opencode_route(
            conn, candidate.handle, current.route
        ):
            raise CallboardError(
                f"handle '{candidate.handle}' changed while admitting;"
                f" current route is {current.route or '-'}",
                code="handle_taken",
            )
        check_dm_admission(conn, candidate)
        return
    check_dm_admission(conn, candidate)
    conn.execute(
        "INSERT INTO participants (handle, kind, route, created_at, last_active_at)"
        " VALUES (?, 'agent', ?, ?, ?)",
        (candidate.handle, candidate.handle, now, now),
    )


def join_participant(
    conn: sqlite3.Connection,
    handle: str,
    kind: ParticipantKind,
    route: str | None,
    now: str,
    session: Session = Session(),
) -> JoinOutcome:
    if NAME.fullmatch(handle) is None:
        raise CallboardError("joining requires a local handle", code="usage")
    routes = dict.fromkeys([*([route] if route else []), *session.routes])
    with write(conn):
        previous = participant(conn, handle, include_pruned=True)
        if session.reclaim_route is not None and (
            previous is None
            or previous.kind != "agent"
            or previous.pruned_at is not None
            or previous.route != session.reclaim_route
            or session.reclaim_revision is None
            or binding_guard(conn, handle) != (session.reclaim_revision, session.reclaim_route)
        ):
            raise CallboardError(
                f"handle '{handle}' changed while checking its route; "
                f"current route is {previous.route if previous and previous.route else '-'}",
                code="handle_taken",
                extra={
                    "handle": handle,
                    "current_route": previous.route if previous else None,
                    "requested_route": route,
                    "expected_route": session.reclaim_route,
                },
            )
        if session.live_routes is not None and holder_mark(conn, handle) != session.checked_holder:
            session = replace(
                session, live_routes=None, unknown="the handle changed during the check"
            )
        refusal = taken(handle, kind, previous, session)
        if refusal:
            raise CallboardError(refusal, code="handle_taken")
        check_route_replacement(
            handle,
            kind,
            route,
            (previous.kind, previous.route) if previous else (None, None),
            session.reclaim_route if session.reclaim_route is not None else session.replace_route,
        )
        displaced_members = tuple(
            dict.fromkeys(
                other
                for each in routes
                for other in participants_with_route(conn, each, include_pruned=True)
                if other.handle != handle
            )
        )
        if kind == "agent":
            _check_exact_opencode_join(conn, handle, route, previous, displaced_members, session)
        displaced = tuple(other.handle for other in displaced_members)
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
        if binding_guard(conn, handle)[0] is not None:
            conn.execute(
                "UPDATE binding_guard SET revision = revision + 1, native_route = ? "
                "WHERE handle = ? AND native_route IS NOT ?",
                (session.native_route, handle, session.native_route),
            )
        if session.session_id is not None:
            conn.execute(
                "UPDATE invitations SET recipient = ? WHERE session_id = ? AND recipient IS NULL",
                (handle, session.session_id),
            )
        returning = previous is not None and previous.pruned_at is not None
        ended = (
            _end_away(conn, handle, now)
            if not session.preserve_away and (returning or rebinds(previous, kind, route))
            else None
        )
        still_away = session.preserve_away and ended is None and bool(away_of(conn, [handle], now))
    created_at = previous.created_at if previous else now
    return JoinOutcome(
        Participant(handle, kind, route, created_at),
        previous,
        displaced,
        ended is not None,
        still_away,
    )


CAP_EXEMPT_AWAY_RINGS = (
    "UPDATE receipts SET ping = 'idle'"
    " WHERE ping = 'now' AND ping_state = 'pending' AND bellhop_id IS NULL AND read_at IS NULL"
    " AND recipient IN (SELECT value FROM json_each(:handles))"
    " AND (message_id || ':' || recipient) IN (SELECT value FROM json_each(:exempt))"
)
NOT_EXEMPT_AWAY = (
    " AND (message_id || ':' || recipient) NOT IN (SELECT value FROM json_each(:exempt))"
)
HOLD_AWAY_RINGS = (
    "UPDATE receipts SET ping = 'hold', inline = 0"
    " WHERE ping IN ('idle', 'now') AND ping_state = 'pending'"
    " AND bellhop_id IS NULL AND read_at IS NULL"
    " AND recipient IN (SELECT value FROM json_each(:handles))"
)
DROP_EXACT_AWAY_RINGS = (
    "UPDATE receipts SET ping = 'none', ping_state = NULL, inline = 0"
    " WHERE ping IN ('idle', 'now') AND ping_state = 'pending'"
    " AND bellhop_id IS NULL AND read_at IS NULL"
    " AND recipient IN (SELECT value FROM json_each(:handles))"
)
HOLD_SCOPE = " AND message_id IN (SELECT value FROM json_each(:ids))"
REMOTE_HOLD_SCOPE = (
    " AND EXISTS (SELECT 1 FROM message_origins AS o"
    " WHERE o.message_id = receipts.message_id AND o.relay_peer IS NOT NULL)"
)
# ping != 'none' and +recipient select a partial index of pending rings, not all unread history.
REMOTE_AWAY_RINGS = (
    "SELECT 1 FROM receipts"
    " WHERE ping != 'none' AND ping IN ('idle', 'now') AND ping_state = 'pending'"
    " AND bellhop_id IS NULL AND read_at IS NULL"
    " AND +recipient IN (SELECT value FROM json_each(:handles))"
)


def away_now(conn: sqlite3.Connection, now: str) -> dict[str, Away]:
    rows = conn.execute(
        "SELECT * FROM away WHERE ends_at IS NULL OR ends_at > ? ORDER BY handle", (now,)
    )
    return {
        row["handle"]: Away(row["handle"], row["note"], row["ends_at"], row["started_at"])
        for row in rows
    }


def away_of(conn: sqlite3.Connection, handles: Sequence[str], now: str) -> dict[str, Away]:
    wanted = set(handles)
    return {handle: away for handle, away in away_now(conn, now).items() if handle in wanted}


def set_away(conn: sqlite3.Connection, away: Away) -> None:
    with write(conn):
        live = json.dumps(list(away_now(conn, away.started_at)))
        conn.execute(
            "DELETE FROM away WHERE handle NOT IN (SELECT value FROM json_each(?))", (live,)
        )
        conn.execute(
            "INSERT INTO away (handle, note, ends_at, started_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (handle) DO UPDATE SET note = excluded.note,"
            " ends_at = excluded.ends_at, started_at = excluded.started_at",
            (away.handle, away.note, away.ends_at, away.started_at),
        )


def _end_away(conn: sqlite3.Connection, handle: str, now: str) -> Away | None:
    found = away_of(conn, [handle], now).get(handle)
    conn.execute("DELETE FROM away WHERE handle = ?", (handle,))
    return found


def end_away(conn: sqlite3.Connection, handle: str, now: str) -> Away | None:
    with write(conn):
        return _end_away(conn, handle, now)


def has_remote_away_rings(conn: sqlite3.Connection, now: str) -> bool:
    handles = list(away_now(conn, now))
    if not handles:
        return False
    with closing(
        conn.execute(REMOTE_AWAY_RINGS + REMOTE_HOLD_SCOPE, {"handles": json.dumps(handles)})
    ) as found:
        return found.fetchone() is not None


def hold_away_rings(
    conn: sqlite3.Connection,
    message_ids: Sequence[str] | None,
    now: str,
    *,
    recipients: Sequence[str] | None = None,
    exempt: Collection[tuple[str, str]] = (),
    remote_only: bool = False,
) -> None:
    handles = list(away_now(conn, now) if recipients is None else away_of(conn, recipients, now))
    if not handles:
        return
    exact = exact_opencode_handles(conn, handles)
    regular = [handle for handle in handles if handle not in exact]
    scope = ("" if message_ids is None else HOLD_SCOPE) + (REMOTE_HOLD_SCOPE if remote_only else "")
    ids = json.dumps(list(message_ids or []))
    exempt_json = json.dumps(
        [f"{message_id}:{recipient}" for message_id, recipient in sorted(exempt)]
    )
    exclude = NOT_EXEMPT_AWAY if exempt else ""
    if exempt:
        conn.execute(
            CAP_EXEMPT_AWAY_RINGS + scope,
            {"handles": json.dumps(handles), "ids": ids, "exempt": exempt_json},
        )
    if regular:
        conn.execute(
            HOLD_AWAY_RINGS + scope + exclude,
            {"handles": json.dumps(regular), "ids": ids, "exempt": exempt_json},
        )
    if exact:
        conn.execute(
            DROP_EXACT_AWAY_RINGS + scope + exclude,
            {"handles": json.dumps(sorted(exact)), "ids": ids, "exempt": exempt_json},
        )
