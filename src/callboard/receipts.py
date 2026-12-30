# ruff: noqa: S608 — query fragments are fixed; all values are bound.
import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from typing import Literal

from callboard.conversations import conversation_of
from callboard.federation_store import enqueue_reads
from callboard.group_store import CALLER_CAN_READ_POST, GROUP_POST_JOINS, VISIBLE_THREAD
from callboard.models import (
    Attention,
    ConversationKind,
    Delivery,
    DestinationDelivery,
    InboxEntry,
    Message,
    Notification,
    Ping,
    Receipt,
    ThreadRef,
    WaitingRing,
    attention_level,
    waiting_rings,
)
from callboard.text import thread_subject


def ring_level(*, now: bool) -> Notification:
    return "now" if now else "idle"


def attended[P: Ping](
    kind: ConversationKind,
    level: Attention | None,
    *,
    requested: P,
    mentioned: bool,
    silenced: bool,
) -> P | Literal["none", "now"]:
    if silenced:
        return "none"
    if requested == "now":
        return "now"
    effective = attention_level(kind, level)
    if effective == "all" or (effective == "mentions" and mentioned):
        return requested
    return "none"


def hold_away(
    pings: Mapping[str, Ping],
    away: Collection[str],
    *,
    exempt: Collection[str] = (),
) -> dict[str, Ping]:
    return {
        handle: (
            "idle"
            if handle in exempt and ping in {"idle", "now"}
            else "hold"
            if ping != "none"
            else ping
        )
        if handle in away
        else ping
        for handle, ping in pings.items()
    }


def ping_for(level: Ping, route: str | None) -> Ping:
    return "none" if route is None else level


INLINE_LIMIT = 500


def is_inline(ping: Ping, body: str, *, attached: bool) -> bool:
    return ping in {"idle", "now"} and len(body) <= INLINE_LIMIT and not attached


def insert_receipts(
    conn: sqlite3.Connection,
    message: Message,
    pings: Mapping[str, Ping],
    *,
    attached: bool,
    inline_allowed: bool = True,
) -> None:
    conn.executemany(
        "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
        " VALUES (?, ?, ?, ?, ?)",
        [
            (
                message.id,
                recipient,
                ping,
                None if ping == "none" else "pending",
                int(
                    inline_allowed
                    and not message.flagged
                    and is_inline(ping, message.body, attached=attached)
                ),
            )
            for recipient, ping in sorted(pings.items())
        ],
    )


_DELIVERY_COLUMNS = """
CASE WHEN o.relay_peer IS NOT NULL AND instr(r.recipient, '/') = 0 THEN 'received'
     ELSE coalesce(d.state, {report_state}) END AS delivery_state,
CASE WHEN o.relay_peer IS NOT NULL AND instr(r.recipient, '/') = 0 THEN NULL
     WHEN d.state IS NOT NULL THEN d.error ELSE {report_error} END AS delivery_error
"""
_DELIVERY_JOINS = """
LEFT JOIN receipts AS r ON r.message_id = :id AND r.recipient = a.recipient
LEFT JOIN message_origins AS o ON o.message_id = :id
LEFT JOIN federation_deliveries AS d ON d.message_id = :id AND d.recipient = a.recipient
"""
_REPORT_JOIN = "LEFT JOIN group_reports AS g ON g.message_id = :id AND g.reader = a.recipient"


def receipts(conn: sqlite3.Connection, message_id: str) -> list[Receipt]:
    rows = conn.execute(
        """WITH recipients AS (
             SELECT recipient FROM receipts WHERE message_id = :id
             UNION SELECT reader FROM group_reports WHERE message_id = :id
           )
           SELECT a.recipient, coalesce(r.ping, 'none') AS ping, r.ping_state, r.bellhop_id,
                  r.inline, coalesce(r.read_at, g.read_at) AS read_at, """
        + _DELIVERY_COLUMNS.format(report_state="g.state", report_error="g.error")
        + " FROM recipients AS a "
        + _DELIVERY_JOINS
        + _REPORT_JOIN
        + " ORDER BY a.recipient",
        {"id": message_id},
    )
    return [
        Receipt(
            message_id,
            row["recipient"],
            row["ping"],
            row["ping_state"],
            row["bellhop_id"],
            bool(row["inline"]),
            row["read_at"],
            (
                None
                if row["delivery_state"] is None
                else Delivery(row["delivery_state"], row["delivery_error"])
            ),
        )
        for row in rows
    ]


def delivery_details(
    conn: sqlite3.Connection, message_id: str, limit: int, *, reports: bool
) -> tuple[DestinationDelivery, ...]:
    candidates = """
SELECT recipient FROM (
  SELECT recipient FROM federation_deliveries WHERE message_id = :id
  ORDER BY recipient LIMIT :limit
)
UNION SELECT recipient FROM (
  SELECT r.recipient FROM message_origins AS o JOIN receipts AS r USING (message_id)
  WHERE o.message_id = :id AND o.relay_peer IS NOT NULL AND instr(r.recipient, '/') = 0
  ORDER BY r.recipient LIMIT :limit
)
"""
    if reports:
        candidates += """
UNION SELECT reader FROM (
  SELECT reader FROM group_reports WHERE message_id = :id ORDER BY reader LIMIT :limit
)
"""
    rows = conn.execute(
        "SELECT a.recipient, "
        + _DELIVERY_COLUMNS.format(
            report_state="g.state" if reports else "NULL",
            report_error="g.error" if reports else "NULL",
        )
        + " FROM ("
        + candidates
        + ") AS a "
        + _DELIVERY_JOINS
        + (_REPORT_JOIN if reports else "")
        + " ORDER BY a.recipient LIMIT :limit",
        {"id": message_id, "limit": limit},
    )
    return tuple(
        DestinationDelivery(
            row["recipient"], Delivery(row["delivery_state"], row["delivery_error"])
        )
        for row in rows
    )


def mark_read(
    conn: sqlite3.Connection,
    message_ids: Sequence[str],
    recipient: str,
    now: str,
    *,
    holder_route: str | None = None,
) -> list[WaitingRing]:
    if not message_ids:
        return []
    changed = conn.execute(
        "UPDATE receipts SET read_at = :now,"
        " tombstone_read = m.deleted_at IS NOT NULL,"
        " holder_route = CASE"
        " WHEN m.deleted_at IS NOT NULL THEN holder_route"
        " WHEN :holder_route IS NOT NULL THEN :holder_route"
        " WHEN inline = 1 AND bellhop_id IS NOT NULL AND ping_state != 'failed' THEN holder_route"
        " ELSE NULL END"
        " FROM messages AS m WHERE m.id = receipts.message_id"
        " AND receipts.message_id IN (SELECT value FROM json_each(:ids))"
        " AND recipient = :recipient AND read_at IS NULL"
        " RETURNING receipts.message_id, tombstone_read, bellhop_id, ping_state",
        {
            "now": now,
            "ids": json.dumps(message_ids),
            "recipient": recipient,
            "holder_route": holder_route,
        },
    ).fetchall()
    enqueue_reads(
        conn,
        [row["message_id"] for row in changed if not row["tombstone_read"]],
        recipient,
        now,
    )
    return waiting_rings(
        (row["message_id"], recipient, row["bellhop_id"], row["ping_state"]) for row in changed
    )


def _thread_ref(
    root: str | None, body: str | None, flagged: bool, *, deleted: bool = False
) -> ThreadRef | None:
    if root is None:
        return None
    if deleted:
        return ThreadRef(root, None, root_deleted=True)
    if flagged:
        return ThreadRef(root, None, subject_flagged=True)
    return ThreadRef(root, None if body is None else thread_subject(body))


def _has_deleted_at(conn: sqlite3.Connection) -> bool:
    return any(row[1] == "deleted_at" for row in conn.execute("PRAGMA table_info(messages)"))


def inbox(
    conn: sqlite3.Connection, recipient: str, *, conversation_id: str | None = None
) -> list[InboxEntry]:
    root_deleted = "t.deleted_at IS NOT NULL" if _has_deleted_at(conn) else "0"
    rows = conn.execute(
        f"""SELECT q.*, t.body AS root_body, t.flagged AS root_flagged,
  {root_deleted} AS root_deleted FROM (
SELECT c.*, count(*) AS unread,
  sum(EXISTS (SELECT 1 FROM mentions x WHERE x.message_id = m.id AND x.handle = :caller)) AS mentioned,
  sum(m.flagged) AS flagged_unread,
  max(m.seq) AS latest,
  m.sender AS latest_sender,"""
        + VISIBLE_THREAD
        + """ AS thread_key
FROM receipts r
JOIN messages m ON m.id = r.message_id
JOIN conversations c ON c.id = m.conversation_id
"""
        + GROUP_POST_JOINS
        + "WHERE r.recipient = :caller AND r.read_at IS NULL"
        + " AND (:conversation IS NULL OR m.conversation_id = :conversation) AND "
        + CALLER_CAN_READ_POST
        + """
GROUP BY c.id, thread_key
) AS q LEFT JOIN messages AS t ON t.id = q.thread_key
ORDER BY q.mentioned > 0 DESC, q.latest DESC""",
        {"caller": recipient, "conversation": conversation_id},
    )
    return [
        InboxEntry(
            conversation_of(row),
            row["unread"],
            row["mentioned"],
            row["latest_sender"],
            row["flagged_unread"],
            _thread_ref(
                row["thread_key"],
                row["root_body"],
                bool(row["root_flagged"]),
                deleted=bool(row["root_deleted"]),
            ),
        )
        for row in rows
    ]
