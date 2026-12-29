import json
import sqlite3
import unicodedata
from collections.abc import Sequence
from contextlib import suppress
from typing import Literal

from callboard.errors import CallboardError
from callboard.federation_store import CanceledPayloads, cancel_message_work
from callboard.group_wire import (
    MESSAGE_DELETED,
    MESSAGE_DELETED_UNCONFIRMED,
    PARENT_DELIVERY_FAILED,
)
from callboard.models import Deletion, DeletionRecipient, Evidence, WaitingReply
from callboard.store import (
    busy_at_most,
    durable_write,
    has_deletions,
    message_peers,
    schema_version,
)

NO_REASON = "no reason given"
REASON_LIMIT = 500
QUOTED_RUN = 12
TOMBSTONE = "[deleted]"
READ_STATES = frozenset({"confirmed", "read"})


def tombstone_text(deletion: Deletion) -> str:
    who = deletion.deleted_by or "the local operator"
    return f"{TOMBSTONE}\nby {who} at {deletion.deleted_at}: {deletion.reason}"


def _folded(text: str) -> str:
    return " ".join(text.split()).casefold()


def _needs_boundary(char: str) -> bool:
    return char.isalnum() and unicodedata.east_asian_width(char) not in ("W", "F")


def _bounded_match(reason: str, body: str) -> bool:
    if not body:
        return False
    check_left = _needs_boundary(body[0])
    check_right = _needs_boundary(body[-1])
    start = 0
    while (at := reason.find(body, start)) != -1:
        end = at + len(body)
        left_ok = not check_left or at == 0 or not _needs_boundary(reason[at - 1])
        right_ok = not check_right or end == len(reason) or not _needs_boundary(reason[end])
        if left_ok and right_ok:
            return True
        start = at + 1
    return False


def _shares_run(reason: str, body: str) -> Literal["full", "part"] | None:
    if len(body) < QUOTED_RUN:
        return "full" if _bounded_match(reason, body) else None
    matched = any(
        reason[start : start + QUOTED_RUN] in body for start in range(len(reason) - QUOTED_RUN + 1)
    )
    return "part" if matched else None


def quote_match(reason: str, body: str) -> Literal["full", "part"] | None:
    return _shares_run(reason, body.strip()) or _shares_run(_folded(reason), _folded(body))


def _deletion(row: sqlite3.Row) -> Deletion:
    return Deletion(
        message_id=row["message_id"],
        conversation_id=row["conversation_id"],
        sender=row["sender"],
        deleted_by=row["deleted_by"],
        authority=row["authority"],
        observed_handle=row["observed_handle"],
        deleted_at=row["deleted_at"],
        reason=row["reason"],
        queued_canceled=row["queued_canceled"],
        queued_unidentified=row["queued_unidentified"],
        peer_locations=tuple(json.loads(row["peer_locations"])),
        peer_locations_complete=bool(row["peer_locations_complete"]),
    )


def find_deletion(conn: sqlite3.Connection, message_id: str) -> Deletion | None:
    if not has_deletions(conn):
        return None
    row = conn.execute(
        "SELECT * FROM message_deletions WHERE message_id = ?", (message_id,)
    ).fetchone()
    return None if row is None else _deletion(row)


def recent_deletions(conn: sqlite3.Connection, limit: int) -> list[Deletion]:
    if not has_deletions(conn):
        return []
    rows = conn.execute(
        "SELECT * FROM (SELECT rowid AS position, * FROM message_deletions"
        " ORDER BY rowid DESC LIMIT ?) ORDER BY position",
        (limit,),
    )
    return [_deletion(row) for row in rows]


def deletion_recipients(conn: sqlite3.Connection, message_id: str) -> list[DeletionRecipient]:
    rows = conn.execute(
        "SELECT * FROM deletion_recipients WHERE message_id = ? ORDER BY recipient", (message_id,)
    )
    return [
        DeletionRecipient(
            row["recipient"],
            row["evidence"],
            row["detail"],
            row["bellhop_copy"],
            row["notice"],
            row["notice_detail"],
            row["notice_bellhop_id"],
        )
        for row in rows
    ]


def original_body(
    conn: sqlite3.Connection, message_id: str, *, sender: str | None
) -> tuple[str, str, str]:
    row = conn.execute(
        """SELECT conversation_id, sender, body,
                  EXISTS (SELECT 1 FROM message_redactions WHERE message_id = m.id) AS redacted
           FROM messages AS m WHERE id = ?""",
        (message_id,),
    ).fetchone()
    if sender is not None and (row is None or row["sender"] != sender):
        raise CallboardError(
            f"no message {message_id} sent by {sender} from this machine", code="message_not_found"
        )
    if row is None:
        raise CallboardError(f"no message {message_id}", code="message_not_found")
    if row["redacted"]:
        raise CallboardError(
            f"{message_id} was redacted; a redacted message cannot be deleted",
            code="message_redacted",
        )
    return row["conversation_id"], row["sender"], row["body"]


def _local_evidence(row: sqlite3.Row) -> tuple[Evidence, str]:
    if row["read_at"] is not None:
        return "known", "read"
    if row["ping_state"] == "failed":
        if row["inline"] and row["bellhop_id"] is not None:
            return "uncertain", "ring_undelivered"
        return "none", "ring_failed"
    if row["bellhop_id"] is None:
        return ("uncertain", "ring_unsettled") if row["ping_state"] else ("none", "not_rung")
    if not row["inline"]:
        return "uncertain", "pointer_only"
    if row["ping_state"] in READ_STATES:
        return "known", "inline_ring"
    return "uncertain", "ring_unsettled"


def _remote_evidence(row: sqlite3.Row, never_sent: frozenset[str]) -> tuple[Evidence, str]:
    if row["read_at"] is not None:
        return "known", "read"
    if row["recipient"] in never_sent:
        return "none", "canceled_before_send"
    return "uncertain", "peer_copy"


def _record_recipients(
    conn: sqlite3.Connection, message_id: str, never_sent: frozenset[str]
) -> None:
    rows = conn.execute(
        """SELECT recipient, ping_state, bellhop_id, inline, read_at, holder_route FROM receipts
           WHERE message_id = :id
           UNION ALL SELECT reader, NULL, NULL, 0, read_at, NULL FROM group_reports AS g
           WHERE message_id = :id AND NOT EXISTS (
             SELECT 1 FROM receipts WHERE message_id = :id AND recipient = g.reader
           )""",
        {"id": message_id},
    ).fetchall()
    judged = [
        (
            row,
            *(
                _remote_evidence(row, never_sent)
                if "/" in row["recipient"]
                else _local_evidence(row)
            ),
        )
        for row in rows
    ]
    conn.executemany(
        "INSERT INTO deletion_recipients"
        " (message_id, recipient, evidence, detail, holder_route, bellhop_copy, notice)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                message_id,
                row["recipient"],
                evidence,
                detail,
                row["holder_route"],
                row["bellhop_id"] if row["inline"] else None,
                "pending" if evidence == "known" else None,
            )
            for row, evidence, detail in judged
        ],
    )


def _record_author(conn: sqlite3.Connection, message_id: str) -> None:
    conn.execute(
        "INSERT INTO deletion_recipients"
        " (message_id, recipient, evidence, detail, holder_route, notice)"
        " SELECT id, sender, 'author', 'author', sender_route, 'pending' FROM messages"
        " WHERE id = ? ON CONFLICT DO NOTHING",
        (message_id,),
    )


def _silence_rings(conn: sqlite3.Connection, message_id: str) -> None:
    conn.execute(
        """UPDATE receipts SET ping = 'none',
             ping_state = CASE WHEN bellhop_id IS NULL AND ping_state = 'pending' THEN NULL
                               ELSE ping_state END
           WHERE message_id = ? AND read_at IS NULL""",
        (message_id,),
    )


def _peers(
    conn: sqlite3.Connection, message_id: str, canceled: CanceledPayloads, body: str
) -> tuple[Sequence[str], bool]:
    peers, truncated, unknown = message_peers(conn, message_id, schema_version(conn), (), body)
    return sorted({*peers, *canceled.peers}), not truncated and not unknown


def delete_message(
    conn: sqlite3.Connection,
    message_id: str,
    reason: str | None,
    now: str,
    *,
    sender: str | None,
    observed: str | None = None,
) -> tuple[Deletion, bool]:
    previous_secure = int(conn.execute("PRAGMA secure_delete").fetchone()[0])
    conn.execute("PRAGMA secure_delete = ON")
    try:
        with durable_write(conn):
            existing = find_deletion(conn, message_id)
            if existing is not None:
                return existing, False
            conversation_id, original_sender, body = original_body(conn, message_id, sender=sender)
            if reason is not None and (matched := quote_match(reason, body)) is not None:
                raise reason_quotes_message(matched)
            canceled = cancel_message_work(conn, message_id)
            peers, complete = _peers(conn, message_id, canceled, body)
            deletion = Deletion(
                message_id=message_id,
                conversation_id=conversation_id,
                sender=original_sender,
                deleted_by=sender,
                authority="local_operator" if sender is None else "sender",
                observed_handle=observed if sender is None else None,
                deleted_at=now,
                reason=NO_REASON if reason is None else reason,
                queued_canceled=canceled.count,
                queued_unidentified=canceled.unidentified,
                peer_locations=tuple(peers),
                peer_locations_complete=complete and not canceled.unidentified,
            )
            conn.execute(
                "INSERT INTO message_deletions (message_id, conversation_id, sender, deleted_by,"
                " authority, observed_handle, deleted_at, reason, queued_canceled,"
                " queued_unidentified, peer_locations, peer_locations_complete)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    message_id,
                    conversation_id,
                    original_sender,
                    sender,
                    deletion.authority,
                    deletion.observed_handle,
                    now,
                    deletion.reason,
                    canceled.count,
                    canceled.unidentified,
                    json.dumps(list(peers)),
                    int(deletion.peer_locations_complete),
                ),
            )
            _record_recipients(conn, message_id, canceled.never_sent)
            if sender is None:
                _record_author(conn, message_id)
            _silence_rings(conn, message_id)
            conn.execute(
                "UPDATE messages SET body = ?, deleted_at = ? WHERE id = ?",
                (tombstone_text(deletion), now, message_id),
            )
    finally:
        conn.execute(f"PRAGMA secure_delete = {previous_secure}")
    return deletion, True


def clean_store(conn: sqlite3.Connection) -> bool:
    vacuumed = False
    with suppress(sqlite3.Error), busy_at_most(conn, 0.5):
        conn.execute("VACUUM")
        vacuumed = True
    checkpointed = False
    with suppress(sqlite3.Error), busy_at_most(conn, 0):
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        checkpointed = int(busy) == 0
    return vacuumed and checkpointed


def reason_quotes_message(match: Literal["full", "part"] = "part") -> CallboardError:
    if match == "full":
        return CallboardError(
            "the reason repeats the message; describe why without quoting it, or pass --no-reason",
            code="usage",
        )
    return CallboardError(
        "the reason repeats part of the message; describe why without quoting it"
        " (12 shared characters, such as one long word, is enough)",
        code="usage",
    )


_WAITING_REPLIES = f"""WITH RECURSIVE below(id) AS (
  SELECT id FROM messages WHERE parent_id = :id
  UNION ALL SELECT m.id FROM messages AS m JOIN below ON m.parent_id = below.id
), waiting AS (
  SELECT d.message_id, d.recipient, d.state FROM below
  JOIN federation_deliveries AS d ON d.message_id = below.id
  JOIN federation_deliveries AS p ON p.message_id = :id AND p.recipient = d.recipient
  WHERE p.state = 'failed' AND p.error IN ('{MESSAGE_DELETED}', '{MESSAGE_DELETED_UNCONFIRMED}')
    AND (d.state = 'queued' OR d.error = '{PARENT_DELIVERY_FAILED}')
  UNION ALL
  SELECT g.message_id, i.home, g.submission FROM below
  JOIN group_posts AS g ON g.message_id = below.id
  JOIN group_instances AS i ON i.id = g.instance_id
  JOIN group_posts AS p ON p.message_id = :id
  WHERE p.submission = 'failed' AND p.error = '{MESSAGE_DELETED_UNCONFIRMED}'
    AND (g.submission = 'queued' OR g.error = '{PARENT_DELIVERY_FAILED}')
)
SELECT w.*, m.sender FROM waiting AS w JOIN messages AS m ON m.id = w.message_id
ORDER BY m.seq, w.recipient"""  # noqa: S608


def waiting_replies(conn: sqlite3.Connection, message_id: str) -> list[WaitingReply]:
    return [
        WaitingReply(
            row["message_id"],
            row["sender"],
            row["recipient"],
            "failed" if row["state"] == "failed" else "expected_to_fail",
        )
        for row in conn.execute(_WAITING_REPLIES, {"id": message_id})
    ]
