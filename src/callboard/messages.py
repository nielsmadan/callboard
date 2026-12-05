# ruff: noqa: S608 — query fragments are fixed; all values are bound.
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import replace

from callboard.attachments import insert_attachments
from callboard.conversations import (
    active_members,
    conversation,
    conversation_of,
    ensure_dm,
    require_member,
    require_participants,
)
from callboard.errors import CallboardError
from callboard.group_store import CALLER_CAN_READ_POST, GROUP_POST_JOINS
from callboard.mentions import mentioned
from callboard.models import (
    Attachment,
    AuditOutcome,
    Conversation,
    Delivery,
    Message,
    Ping,
    SearchHit,
    SearchQuery,
    Sequenced,
)
from callboard.receipts import insert_receipts, mark_read, ping_for, ring_level
from callboard.store import durable_write, insert_audit, participant, write


def message_of(row: sqlite3.Row) -> Message:
    columns = row.keys()
    state = row["submission"] if "submission" in columns else None
    return Message(
        row["id"],
        row["conversation_id"],
        row["sender"],
        row["body"],
        row["visible_parent"] if "visible_parent" in columns else row["parent_id"],
        row["created_at"],
        flagged="flagged" in columns and bool(row["flagged"]),
        group_position=row["group_position"] if "group_position" in columns else None,
        submission=None if state is None else Delivery(state, row["submission_error"]),
    )


def message(conn: sqlite3.Connection, message_id: str) -> Message | None:
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    return None if row is None else message_of(row)


_MESSAGE_VIEW = (
    """
SELECT m.*, CASE WHEN i.shared THEN g.position END AS group_position,
  i.shared, g.submission, g.error AS submission_error,
  CASE WHEN i.shared IS NOT 1 OR EXISTS (
    SELECT 1 FROM group_post_audience WHERE message_id = m.parent_id AND handle = :caller
  ) THEN m.parent_id END AS visible_parent
FROM messages AS m """
    + GROUP_POST_JOINS
)
_GROUP_ORDER = """
coalesce(i.version, 0) DESC, coalesce(g.position, 9223372036854775807) DESC, m.seq DESC
"""


def require_message(
    conn: sqlite3.Connection, message_id: str, caller: str
) -> tuple[Conversation, Message]:
    row = conn.execute(
        _MESSAGE_VIEW + " WHERE m.id = :id AND (i.shared IS NOT 1 OR " + CALLER_CAN_READ_POST + ")",
        {"id": message_id, "caller": caller},
    ).fetchone()
    if row is None:
        raise CallboardError(f"no message {message_id}", code="message_not_found")
    item = message_of(row)
    if not row["shared"]:
        return require_member(conn, item.conversation_id, caller), item
    found = conversation(conn, item.conversation_id)
    if found is None:
        raise CallboardError(f"no message {message_id}", code="message_not_found")
    return found, item


def _history_access(
    conn: sqlite3.Connection, conversation_id: str, caller: str
) -> tuple[Conversation, bool]:
    params = {"conversation": conversation_id, "caller": caller}
    access = conn.execute(
        """SELECT c.*, EXISTS (
            SELECT 1 FROM members WHERE conversation_id = c.id AND handle = :caller
          ) AS member, CASE WHEN c.kind = 'group' THEN EXISTS (
            SELECT 1 FROM group_instances WHERE conversation_id = c.id AND shared
          ) ELSE 0 END AS shared
          FROM conversations AS c WHERE id = :conversation""",
        params,
    ).fetchone()
    shared = access is not None and bool(access["shared"])
    if access is not None and access["member"]:
        return conversation_of(access), shared
    if access is not None and shared:
        prior = conn.execute(
            """SELECT 1 FROM group_instances AS i
               WHERE i.conversation_id = :conversation AND i.shared AND EXISTS (
                 SELECT 1 FROM group_posts AS g WHERE g.instance_id = i.id AND EXISTS (
                   SELECT 1 FROM group_post_audience WHERE message_id = g.message_id
                     AND handle = :caller
                 )
               ) LIMIT 1""",
            params,
        ).fetchone()
        if prior is not None:
            return conversation_of(access), True
    return require_member(conn, conversation_id, caller), shared


def check_parent(
    conn: sqlite3.Connection,
    parent_id: str | None,
    conversation_id: str,
    *,
    caller: str,
) -> None:
    if parent_id is None:
        return
    try:
        _, parent = require_message(conn, parent_id, caller)
    except CallboardError as error:
        if error.code not in ("message_not_found", "not_a_member", "conversation_not_found"):
            raise
        raise CallboardError(
            f"--reply-to: no message {parent_id}", code="message_not_found"
        ) from error
    if parent.conversation_id != conversation_id:
        raise CallboardError(
            f"--reply-to: {parent_id} is in another conversation ({parent.conversation_id})",
            code="usage",
        )


def insert_message(
    conn: sqlite3.Connection, draft: Message, attachments: Sequence[Attachment] = ()
) -> None:
    conn.execute(
        "INSERT INTO messages (id, conversation_id, sender, body, parent_id, created_at, flagged)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            draft.id,
            draft.conversation_id,
            draft.sender,
            draft.body,
            draft.parent_id,
            draft.created_at,
            draft.flagged,
        ),
    )
    insert_attachments(conn, draft.id, attachments)


def insert_delivery(
    conn: sqlite3.Connection,
    draft: Message,
    attachments: Sequence[Attachment],
    pings: Mapping[str, Ping],
    flag: AuditOutcome | None,
    *,
    inline_allowed: bool = True,
) -> Message:
    stored = replace(draft, flagged=True) if flag is not None else draft
    insert_message(conn, stored, attachments)
    insert_receipts(conn, stored, pings, attached=bool(attachments), inline_allowed=inline_allowed)
    if flag is not None:
        conn.execute(
            "UPDATE conversations SET subject_flagged = 1"
            " WHERE id = ? AND kind = 'mail' AND subject_flagged = 0",
            (stored.conversation_id,),
        )
        insert_audit(conn, stored, pings, flag)
    return stored


def send_direct(
    conn: sqlite3.Connection,
    draft: Message,
    recipient: str,
    attachments: Sequence[Attachment] = (),
    *,
    level: Ping,
    flag: AuditOutcome | None = None,
) -> Message:
    with write(conn):
        require_participants(conn, [recipient])
        conversation_id = ensure_dm(conn, draft.sender, recipient, draft.created_at)
        check_parent(conn, draft.parent_id, conversation_id, caller=draft.sender)
        return insert_delivery(
            conn,
            replace(draft, conversation_id=conversation_id),
            attachments,
            {recipient: ping_for(level, route_of_handle(conn, recipient))},
            flag,
        )


def route_of_handle(conn: sqlite3.Connection, handle: str) -> str | None:
    found = participant(conn, handle)
    return found.route if found else None


def send_group(
    conn: sqlite3.Connection,
    draft: Message,
    attachments: Sequence[Attachment] = (),
    *,
    now: bool,
    flag: AuditOutcome | None = None,
) -> tuple[Message, tuple[str, ...]]:
    require_member(conn, draft.conversation_id, draft.sender)
    check_parent(conn, draft.parent_id, draft.conversation_id, caller=draft.sender)
    handles = active_members(conn, draft.conversation_id)
    tagged = mentioned(draft.body, handles, draft.sender)
    stored = insert_delivery(
        conn,
        draft,
        attachments,
        {
            handle: ping_for(
                ring_level(now=now) if handle in tagged else "none",
                route_of_handle(conn, handle),
            )
            for handle in handles
            if handle != draft.sender
        },
        flag,
    )
    insert_mentions(conn, stored.id, tagged)
    return stored, tagged


def insert_mentions(conn: sqlite3.Connection, message_id: str, handles: Sequence[str]) -> None:
    conn.executemany(
        "INSERT INTO mentions (message_id, handle) VALUES (?, ?)",
        [(message_id, handle) for handle in handles],
    )


def history(
    conn: sqlite3.Connection,
    conversation_id: str,
    limit: int,
    caller: str,
    *,
    anchor: str | None = None,
) -> tuple[Conversation, list[Message]]:
    params = {"conversation": conversation_id, "caller": caller, "anchor": anchor, "limit": limit}
    found, shared = _history_access(conn, conversation_id, caller)
    if shared:
        rows = conn.execute(
            _MESSAGE_VIEW
            + " LEFT JOIN group_posts AS a ON a.message_id = :anchor"
            + " WHERE m.conversation_id = :conversation AND "
            + CALLER_CAN_READ_POST
            + " AND (a.instance_id IS NULL OR g.instance_id = a.instance_id)"
            + " ORDER BY "
            + _GROUP_ORDER
            + " LIMIT :limit",
            params,
        )
    else:
        rows = conn.execute(
            "SELECT * FROM messages WHERE conversation_id = :conversation"
            " ORDER BY seq DESC LIMIT :limit",
            params,
        )
    return found, [message_of(row) for row in reversed(rows.fetchall())]


def read_conversation(
    conn: sqlite3.Connection, conversation_id: str, caller: str, now: str, *, peek: bool
) -> tuple[Conversation, list[Message]]:
    with write(conn) if peek else durable_write(conn):
        found, shared = _history_access(conn, conversation_id, caller)
        view = _MESSAGE_VIEW if shared else "SELECT m.* FROM messages AS m"
        visible = " AND " + CALLER_CAN_READ_POST if shared else ""
        order = _GROUP_ORDER if shared else "m.seq DESC"
        rows = conn.execute(
            view
            + " JOIN receipts AS r ON r.message_id = m.id"
            + " WHERE m.conversation_id = :conversation AND r.recipient = :caller"
            " AND r.read_at IS NULL" + visible + " ORDER BY " + order,
            {"conversation": conversation_id, "caller": caller},
        )
        unread = [message_of(row) for row in reversed(rows.fetchall())]
        if not peek:
            mark_read(conn, [item.id for item in unread], caller, now)
    return found, unread


def read_message(
    conn: sqlite3.Connection, message_id: str, caller: str, now: str, *, peek: bool
) -> tuple[Conversation, Message]:
    with write(conn) if peek else durable_write(conn):
        thread, found = require_message(conn, message_id, caller)
        if not peek:
            mark_read(conn, [found.id], caller, now)
    return thread, found


_SEARCH = (
    """SELECT c.*, m.seq AS message_seq, m.id AS message_id, m.sender AS message_sender,
  m.body AS message_body, m.created_at AS message_created_at,
  CASE WHEN i.shared IS NOT 1 OR EXISTS (
    SELECT 1 FROM group_post_audience WHERE message_id = m.parent_id AND handle = :caller
  ) THEN m.parent_id END AS message_parent_id
FROM messages AS m
JOIN conversations AS c ON c.id = m.conversation_id"""
    + GROUP_POST_JOINS
    + "WHERE m.flagged = 0 AND "
    + CALLER_CAN_READ_POST
    + """  AND (instr(callboard_casefold(m.body), :text) > 0
    OR (c.kind = 'mail' AND c.subject_flagged = 0 AND m.parent_id IS NULL
      AND instr(callboard_casefold(c.subject), :text) > 0))
  AND (:conversation_id IS NULL OR m.conversation_id = :conversation_id)
  AND (:sender IS NULL OR m.sender = :sender)
  AND (:since IS NULL OR m.created_at >= :since)
  AND (:before IS NULL OR m.created_at < :before)
  AND (NOT :has_attachment OR EXISTS (SELECT 1 FROM attachments a WHERE a.message_id = m.id))
  AND (:include_archived OR :conversation_id IS NOT NULL OR c.archived = 0)
ORDER BY m.seq DESC
LIMIT :limit"""
)


def _hit(row: sqlite3.Row) -> SearchHit:
    found = Message(
        row["message_id"],
        row["id"],
        row["message_sender"],
        row["message_body"],
        row["message_parent_id"],
        row["message_created_at"],
    )
    return SearchHit(Sequenced(row["message_seq"], found), conversation_of(row))


def search_messages(conn: sqlite3.Connection, caller: str, query: SearchQuery) -> list[SearchHit]:
    rows = conn.execute(
        _SEARCH,
        {
            "caller": caller,
            "text": query.text.casefold(),
            "conversation_id": query.conversation_id,
            "sender": query.sender,
            "since": query.since,
            "before": query.before,
            "has_attachment": query.has_attachment,
            "include_archived": query.include_archived,
            "limit": query.limit,
        },
    ).fetchall()
    return [_hit(row) for row in rows]
