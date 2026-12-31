# ruff: noqa: S608 — SQL fragments are fixed by store schema; all values are bound.
import hashlib
import json
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass

from callboard.attachments import attachments_of
from callboard.conversations import aliases_of, canonical_id, conversation_of, openness_of
from callboard.group_store import GROUP_POST_JOINS
from callboard.messages import message_of
from callboard.models import (
    ADMIN_BODY_LIMIT,
    AuditEvent,
    AuditOutcome,
    Batch,
    Conversation,
    ConversationSummary,
    Delivery,
    MessageStatus,
    MessageUpdate,
    Page,
    Sequenced,
    Snapshot,
    StatusBatch,
)
from callboard.receipts import delivery_details
from callboard.store import (
    DELETION_SCHEMA_VERSION,
    MIGRATIONS,
    has_aliases,
    has_archive,
    has_deletions,
    has_description,
    has_screening_audit,
    read_transaction,
    schema_version,
    too_new,
)

MAX_BATCH = 200
MAX_BODY_BYTES = 4_000_000
MAX_DELIVERIES = 64
MAX_TOTAL_DELIVERIES = 32_000
PARTICIPANT_PEERS_SCHEMA = 6
DELIVERY_SCHEMA = 8
SHARED_GROUP_SCHEMA = 10
OBSERVER_JOURNAL_SCHEMA = 12
COMPACT_ADMISSION_SCHEMA = 13

_LOCAL_MEMBER = """
EXISTS (SELECT 1 FROM members AS member
        WHERE member.conversation_id = {conversation} AND instr(member.handle, '/') = 0)
"""
_LOCAL_AUDIENCE = """
EXISTS (SELECT 1 FROM group_audience AS a
        WHERE a.message_id = m.id AND instr(a.handle, '/') = 0)
"""
_GROUP_FIELDS = """
, CASE WHEN i.shared THEN g.position END AS group_position
, g.submission, g.error AS submission_error
, CASE WHEN m.parent_id IS NULL OR i.shared IS NOT 1 OR EXISTS (
    SELECT 1 FROM {audience} AS child
    WHERE child.message_id = m.id AND instr(child.handle, '/') = 0 AND EXISTS (
        SELECT 1 FROM {audience} AS parent
        WHERE parent.message_id = m.parent_id AND parent.handle = child.handle
    )
) THEN m.parent_id END AS visible_parent
"""
_LEGACY_LOCAL_MEMBER = """EXISTS (
    SELECT 1 FROM group_legacy_members WHERE instance_id = i.id AND instr(handle, '/') = 0
)"""

_CHAT_KINDS = "('dm', 'group')"
_CHAT_MESSAGE = f"""EXISTS (
    SELECT 1 FROM conversations AS chat
    WHERE chat.id = m.conversation_id AND chat.kind IN {_CHAT_KINDS}
)"""


@dataclass(frozen=True)
class FeedRevision:
    structure: str
    archived_ids: frozenset[str]


def audit(conn: sqlite3.Connection, limit: int) -> list[AuditEvent]:
    with read_transaction(conn):
        if not has_screening_audit(conn):
            return []
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM screening_audit ORDER BY created_at DESC, seq DESC"
            " LIMIT ?) ORDER BY created_at, seq",
            (limit,),
        )
        return [
            AuditEvent(
                row["attempt_id"],
                row["conversation_id"],
                row["sender"],
                tuple(json.loads(row["recipients"])),
                row["created_at"],
                AuditOutcome(
                    row["action"], row["model"], row["score"], row["category"], row["error_code"]
                ),
            )
            for row in rows
        ]


class _Scope:
    def __init__(self, conn: sqlite3.Connection, *, chats_only: bool = False) -> None:
        self.chats_only = chats_only
        self.version = schema_version(conn)
        if self.version > len(MIGRATIONS):
            raise too_new(self.version, len(MIGRATIONS))
        self.peer_participants = self.version >= PARTICIPANT_PEERS_SCHEMA
        self.deliveries = self.version >= DELIVERY_SCHEMA
        self.shared_groups = self.version >= SHARED_GROUP_SCHEMA
        self.revisioned = self.version >= OBSERVER_JOURNAL_SCHEMA
        self.compact_admission = self.version >= COMPACT_ADMISSION_SCHEMA
        self.deletions = self.version >= DELETION_SCHEMA_VERSION

    @property
    def group_placement(self) -> str:
        return GROUP_POST_JOINS if self.shared_groups else ""

    @property
    def message_fields(self) -> str:
        revision = ", j.revision" if self.revisioned else ""
        if self.deletions:
            revision += ", CASE WHEN m.deleted_at IS NOT NULL THEN m.body END AS tombstone"
        audience = "group_post_audience" if self.compact_admission else "group_audience"
        group = _GROUP_FIELDS.format(audience=audience) if self.shared_groups else ""
        return group + revision

    @property
    def message_joins(self) -> str:
        revisions = (
            " LEFT JOIN observer_messages AS j ON j.message_id = m.id" if self.revisioned else ""
        )
        return self.group_placement + revisions

    @property
    def visible_message(self) -> str:
        if not self.peer_participants:
            return "1"
        local = "instr(m.sender, '/') = 0 OR " + _LOCAL_MEMBER.format(
            conversation="m.conversation_id"
        )
        if not self.shared_groups:
            return f"({local})"
        audience = "g.has_local_audience = 1" if self.revisioned else _LOCAL_AUDIENCE
        if self.compact_admission:
            audience += f" OR (g.position <= i.legacy_through AND {_LEGACY_LOCAL_MEMBER})"
        return f"(CASE WHEN i.shared THEN ({audience}) ELSE ({local}) END)"

    @property
    def fed_message(self) -> str:
        return (
            f"{self.visible_message} AND {_CHAT_MESSAGE}"
            if self.chats_only
            else self.visible_message
        )

    @property
    def fed_conversation(self) -> str:
        visible = self.visible_conversation
        return f"c.kind IN {_CHAT_KINDS} AND {visible}" if self.chats_only else visible

    @property
    def visible_conversation(self) -> str:
        if not self.peer_participants:
            return "1"
        if self.revisioned:
            history = """EXISTS (
                SELECT 1 FROM group_instances AS i
                JOIN group_posts AS g ON g.instance_id = i.id
                WHERE i.conversation_id = c.id AND i.shared = 1 AND g.has_local_audience = 1
            ) OR EXISTS (
                SELECT 1 FROM messages AS m
                LEFT JOIN group_posts AS g ON g.message_id = m.id
                LEFT JOIN group_instances AS i ON i.id = g.instance_id
                WHERE m.conversation_id = c.id AND instr(m.sender, '/') = 0 AND i.shared IS NOT 1
            )"""
        else:
            history = f"""EXISTS (
                SELECT 1 FROM messages AS m {self.group_placement}
                WHERE m.conversation_id = c.id AND {self.visible_message}
            )"""
        if self.compact_admission:
            history = f"""EXISTS (
                SELECT 1 FROM group_instances AS i
                WHERE i.conversation_id = c.id AND i.legacy_through > 0 AND {_LEGACY_LOCAL_MEMBER}
                  AND EXISTS (SELECT 1 FROM group_posts AS g
                              WHERE g.instance_id = i.id AND g.position <= i.legacy_through)
            ) OR {history}"""
        local = _LOCAL_MEMBER.format(conversation="c.id")
        return f"(c.kind NOT IN {_CHAT_KINDS} OR {local} OR {history})"


def _cursor(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
    return int(row[0]) if row else 0


def _statuses(
    conn: sqlite3.Connection, scope: _Scope, rows: Sequence[sqlite3.Row]
) -> dict[str, MessageStatus]:
    if not scope.deliveries:
        return {}
    remaining = MAX_TOTAL_DELIVERIES
    statuses = {}
    for row in rows:
        limit = min(MAX_DELIVERIES, remaining)
        details = delivery_details(conn, row["id"], limit + 1, reports=scope.shared_groups)
        statuses[row["id"]] = MessageStatus(
            row["revision"] if scope.revisioned else None,
            details[:limit],
            len(details) > limit,
        )
        remaining -= min(limit, len(details))
    return statuses


def _sequenced(
    conn: sqlite3.Connection, scope: _Scope, rows: Sequence[sqlite3.Row]
) -> tuple[Sequenced, ...]:
    statuses = _statuses(conn, scope, rows)
    return tuple(
        Sequenced(int(row["seq"]), message_of(row), statuses.get(row["id"], MessageStatus()))
        for row in rows
    )


def _summaries(
    conn: sqlite3.Connection,
    scope: _Scope,
    conversations: Sequence[Conversation],
    upto: int | None = None,
) -> list[ConversationSummary]:
    ids = json.dumps([item.id for item in conversations])
    members: dict[str, list[str]] = {item.id: [] for item in conversations}
    for row in conn.execute(
        "SELECT conversation_id, handle FROM members"
        " WHERE conversation_id IN (SELECT value FROM json_each(?)) ORDER BY handle",
        (ids,),
    ):
        members[row[0]].append(row[1])
    stats = {
        row[0]: (int(row[1]), int(row[2]), int(row[3]))
        for row in conn.execute(
            f"""SELECT m.conversation_id, count(*), min(m.seq), max(m.seq)
                FROM messages AS m {scope.group_placement}
                WHERE m.conversation_id IN (SELECT value FROM json_each(?))
                AND (? IS NULL OR m.seq <= ?) AND {scope.visible_message}
                GROUP BY m.conversation_id""",
            (ids, upto, upto),
        )
    }
    last_rows = conn.execute(
        f"""SELECT m.* {scope.message_fields} FROM messages AS m {scope.message_joins}
            WHERE m.seq IN (SELECT value FROM json_each(?)) ORDER BY m.seq DESC""",
        (json.dumps([last for _, _, last in stats.values()]),),
    ).fetchall()
    lasts = {item.message.conversation_id: item for item in _sequenced(conn, scope, last_rows)}
    aliases = aliases_of(conn, [item.id for item in conversations])
    openness = openness_of(conn, [item.id for item in conversations])
    return [
        ConversationSummary(
            item,
            tuple(members[item.id]),
            stats[item.id][0] if item.id in stats else 0,
            stats[item.id][1] if item.id in stats else None,
            lasts.get(item.id),
            aliases[item.id],
            openness.get(item.id),
        )
        for item in conversations
    ]


def _recency(summary: ConversationSummary) -> tuple[int, int, str]:
    if summary.last is None:
        return (1, 0, summary.conversation.id)
    return (0, -summary.last.seq, summary.conversation.id)


def _other_conversations(conn: sqlite3.Connection, scope: _Scope) -> bool | None:
    if not scope.chats_only:
        return None
    found = conn.execute(
        f"SELECT EXISTS (SELECT 1 FROM conversations WHERE kind NOT IN {_CHAT_KINDS})"
    ).fetchone()
    return bool(found[0])


def _snapshot(
    conn: sqlite3.Connection, *, include_archived: bool = True, chats_only: bool = False
) -> Snapshot:
    scope = _Scope(conn, chats_only=chats_only)
    cursor = _cursor(conn, "messages")
    status_cursor = _cursor(conn, "observer_messages") if scope.revisioned else None
    conversations = [
        found
        for found in (
            conversation_of(row)
            for row in conn.execute(
                f"SELECT c.* FROM conversations AS c WHERE {scope.fed_conversation}"
            )
        )
        if include_archived or not found.archived
    ]
    summaries = _summaries(conn, scope, conversations)
    return Snapshot(
        cursor,
        tuple(sorted(summaries, key=_recency)),
        status_cursor,
        _other_conversations(conn, scope),
    )


def snapshot(
    conn: sqlite3.Connection, *, include_archived: bool = True, chats_only: bool = False
) -> Snapshot:
    with read_transaction(conn):
        return _snapshot(conn, include_archived=include_archived, chats_only=chats_only)


def snapshot_with_fingerprint(
    conn: sqlite3.Connection, *, chats_only: bool = False
) -> tuple[Snapshot, FeedRevision]:
    with read_transaction(conn):
        return _snapshot(conn, chats_only=chats_only), _revision(conn, chats_only=chats_only)


def _visible_conversation(
    conn: sqlite3.Connection, scope: _Scope, conversation_id: str
) -> sqlite3.Row | None:
    found: sqlite3.Row | None = conn.execute(
        f"SELECT c.* FROM conversations AS c WHERE c.id = ? AND {scope.visible_conversation}",
        (conversation_id,),
    ).fetchone()
    return found


def page(
    conn: sqlite3.Connection,
    conversation_id: str,
    *,
    before: int | None,
    limit: int,
    include_summary: bool = True,
) -> Page | None:
    with read_transaction(conn):
        scope = _Scope(conn)
        current = canonical_id(conn, conversation_id)
        found = _visible_conversation(conn, scope, current)
        if found is None:
            return None
        summary = _summaries(conn, scope, [conversation_of(found)])[0] if include_summary else None
        seek = "" if before is None else "AND m.seq < :before"
        with closing(
            conn.execute(
                f"""SELECT m.* {scope.message_fields} FROM messages AS m {scope.message_joins}
                    WHERE m.conversation_id = :conversation {seek}
                    AND {scope.visible_message} ORDER BY m.seq DESC LIMIT :limit""",
                {"conversation": current, "before": before, "limit": limit + 1},
            )
        ) as rows:
            selected, more = _capped(rows, limit)
        items = _sequenced(conn, scope, list(reversed(selected)))
        files = attachments_of(conn, [item.message.id for item in items])
    return Page(found["id"], summary, items, files, more)


def message_statuses(
    conn: sqlite3.Connection, conversation_id: str, message_ids: Sequence[str]
) -> tuple[MessageUpdate, ...] | None:
    with read_transaction(conn):
        scope = _Scope(conn)
        current = canonical_id(conn, conversation_id)
        if _visible_conversation(conn, scope, current) is None:
            return None
        if not scope.revisioned:
            return ()
        selected = conn.execute(
            f"""SELECT m.id, m.seq, m.conversation_id, m.parent_id {scope.message_fields}
                FROM json_each(:ids) AS ids
                CROSS JOIN messages AS m ON m.id = ids.value
                JOIN observer_messages AS j ON j.message_id = m.id
                {scope.group_placement}
                WHERE m.conversation_id = :conversation AND {scope.visible_message}
                ORDER BY m.seq""",
            {"ids": json.dumps(list(dict.fromkeys(message_ids))), "conversation": current},
        ).fetchall()
        return _updates(conn, scope, selected)


def _deletion_count(conn: sqlite3.Connection, scope: _Scope) -> Iterable[sqlite3.Row]:
    if not has_deletions(conn):
        return ()
    chats = (
        " WHERE conversation_id NOT IN"
        f" (SELECT id FROM conversations WHERE kind NOT IN {_CHAT_KINDS})"
        if scope.chats_only
        else ""
    )
    return conn.execute(f"SELECT count(*) FROM message_deletions{chats}")


def _fingerprint(conn: sqlite3.Connection, *, chats_only: bool = False) -> str:
    scope = _Scope(conn, chats_only=chats_only)
    digest = hashlib.sha256()
    digest.update(str(scope.version).encode())
    digest.update(str(_other_conversations(conn, scope)).encode())
    description = "c.description" if has_description(conn) else "NULL"
    conversations = conn.execute(
        f"SELECT c.id, c.created_at, {description} FROM conversations AS c"
        f" WHERE {scope.fed_conversation} ORDER BY c.id"
    ).fetchall()
    firsts = conn.execute(
        "SELECT c.id, (SELECT min(m.seq) FROM messages m WHERE m.conversation_id = c.id)"
        " FROM conversations c WHERE c.id IN (SELECT value FROM json_each(?)) ORDER BY c.id",
        (json.dumps([row["id"] for row in conversations]),),
    )
    members = conn.execute(
        """SELECT conversation_id, handle FROM members
           WHERE conversation_id IN (SELECT value FROM json_each(?))
           ORDER BY conversation_id, handle""",
        (json.dumps([row["id"] for row in conversations]),),
    )
    aliases = (
        conn.execute("SELECT alias, conversation_id FROM conversation_aliases ORDER BY alias")
        if has_aliases(conn)
        else ()
    )
    joining = openness_of(conn, [row["id"] for row in conversations])
    openness = [(group_id, item.local, item.remote) for group_id, item in joining.items()]
    deleted = _deletion_count(conn, scope)
    for rows in (conversations, firsts, members, aliases, deleted, openness):
        digest.update(json.dumps([[*row] for row in rows]).encode())
    return digest.hexdigest()


def _archived_ids(conn: sqlite3.Connection) -> frozenset[str]:
    if not has_archive(conn):
        return frozenset()
    return frozenset(
        row[0] for row in conn.execute("SELECT id FROM conversations WHERE archived = 1")
    )


def _revision(conn: sqlite3.Connection, *, chats_only: bool) -> FeedRevision:
    return FeedRevision(_fingerprint(conn, chats_only=chats_only), _archived_ids(conn))


def fingerprint(conn: sqlite3.Connection) -> str:
    with read_transaction(conn):
        return _fingerprint(conn)


def _encoded_size(body: str) -> int:
    return len(json.dumps(body[:ADMIN_BODY_LIMIT], ensure_ascii=False).encode())


def _capped(rows: Iterable[sqlite3.Row], limit: int) -> tuple[list[sqlite3.Row], bool]:
    taken: list[sqlite3.Row] = []
    size = 0
    for row in rows:
        if len(taken) == limit:
            return taken, True
        size += _encoded_size(row["body"])
        if taken and size > MAX_BODY_BYTES:
            return taken, True
        taken.append(row)
    return taken, False


def batch(
    conn: sqlite3.Connection,
    cursor: int,
    *,
    known_archived: frozenset[str] = frozenset(),
    chats_only: bool = False,
) -> tuple[Batch, FeedRevision]:
    with read_transaction(conn):
        scope = _Scope(conn, chats_only=chats_only)
        with closing(
            conn.execute(
                f"""SELECT m.* {scope.message_fields} FROM messages AS m {scope.message_joins}
                    WHERE m.seq > ? AND {scope.fed_message} ORDER BY m.seq LIMIT ?""",
                (cursor, MAX_BATCH + 1),
            )
        ) as rows:
            selected, full = _capped(rows, MAX_BATCH)
        items = _sequenced(conn, scope, selected)
        last = items[-1].seq if items else cursor
        revision = _revision(conn, chats_only=chats_only)
        changed = revision.archived_ids ^ known_archived
        ids = {item.message.conversation_id for item in items} | changed
        touched = [
            conversation_of(row)
            for row in conn.execute(
                "SELECT c.* FROM conversations AS c"
                f" WHERE c.id IN (SELECT value FROM json_each(?)) AND {scope.fed_conversation}",
                (json.dumps(sorted(ids)),),
            )
        ]
        summaries = _summaries(conn, scope, touched, last)
        files = attachments_of(conn, [item.message.id for item in items])
        scanned = last if full else _cursor(conn, "messages")
    return Batch(
        last, items, files, tuple(sorted(summaries, key=_recency)), full, scanned
    ), revision


def _updates(
    conn: sqlite3.Connection, scope: _Scope, rows: Sequence[sqlite3.Row]
) -> tuple[MessageUpdate, ...]:
    statuses = _statuses(conn, scope, rows)
    return tuple(
        MessageUpdate(
            row["id"],
            row["conversation_id"],
            int(row["seq"]),
            row["visible_parent"],
            row["group_position"],
            None
            if row["submission"] is None
            else Delivery(row["submission"], row["submission_error"]),
            statuses[row["id"]],
            row["tombstone"] if scope.deletions else None,
        )
        for row in rows
    )


def status_changes(
    conn: sqlite3.Connection, revision: int, found: Batch, *, chats_only: bool = False
) -> StatusBatch:
    with read_transaction(conn):
        scope = _Scope(conn, chats_only=chats_only)
        if not scope.revisioned:
            return StatusBatch(revision, ())
        rows = conn.execute(
            f"""SELECT m.id, m.seq, m.conversation_id, m.parent_id {scope.message_fields}
                FROM observer_messages AS j JOIN messages AS m ON m.id = j.message_id
                {scope.group_placement}
                WHERE j.revision > ? AND m.seq <= ? AND {scope.fed_message}
                ORDER BY j.revision LIMIT ?""",
            (revision, found.scanned, MAX_BATCH + 1),
        ).fetchall()
        updated = rows[:MAX_BATCH]
        full = len(updated) < len(rows)
        cursor = int(updated[-1]["revision"]) if full else _cursor(conn, "observer_messages")
        included = {item.message.id: item.status.revision for item in found.messages}
        changed = [row for row in updated if included.get(row["id"]) != row["revision"]]
        updates = _updates(conn, scope, changed)
    return StatusBatch(cursor, updates, full)
