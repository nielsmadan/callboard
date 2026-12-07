import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from callboard.conversations import (
    active_members,
    attention_of,
    require_participants,
)
from callboard.errors import CallboardError
from callboard.mentions import mentioned
from callboard.messages import insert_delivery, require_message, route_of_handle
from callboard.models import (
    Attachment,
    AuditOutcome,
    Conversation,
    Delivered,
    MemberRole,
    Message,
    Ping,
)
from callboard.receipts import attended, ping_for
from callboard.store import away_of, write


@dataclass(frozen=True)
class MailEnvelope:
    subject: str
    roles: Mapping[str, MemberRole]


def mail_level(*, urgent: bool) -> Ping:
    return "idle" if urgent else "hold"


def addressees(sender: str, to: Sequence[str], cc: Sequence[str]) -> dict[str, MemberRole]:
    roles: dict[str, MemberRole] = {handle: "cc" for handle in cc if handle != sender}
    roles.update({handle: "to" for handle in to if handle != sender})
    if not roles:
        raise CallboardError("mail needs a recipient other than you", code="usage")
    return roles


def _pings(
    conn: sqlite3.Connection, draft: Message, recipients: Sequence[str], *, urgent: bool
) -> dict[str, Ping]:
    levels = attention_of(conn, draft.conversation_id, recipients)
    tagged = mentioned(draft.body, recipients, draft.sender)
    return {
        handle: ping_for(
            attended(
                "mail",
                levels[handle],
                requested=mail_level(urgent=urgent),
                mentioned=handle in tagged,
                silenced=False,
            ),
            route_of_handle(conn, handle),
        )
        for handle in recipients
    }


def _delivered(
    conn: sqlite3.Connection,
    draft: Message,
    attachments: Sequence[Attachment],
    pings: Mapping[str, Ping],
    flag: AuditOutcome | None,
) -> Delivered:
    stored = insert_delivery(conn, draft, attachments, pings, flag)
    away = away_of(conn, list(pings), draft.created_at)
    return Delivered(stored, notify_away=tuple(away.values()), via_mail=True)


def send_mail(
    conn: sqlite3.Connection,
    draft: Message,
    envelope: MailEnvelope,
    attachments: Sequence[Attachment] = (),
    *,
    urgent: bool,
    flag: AuditOutcome | None = None,
) -> Delivered:
    with write(conn):
        require_participants(conn, sorted(envelope.roles))
        conn.execute(
            "INSERT INTO conversations (id, kind, subject, created_by, created_at)"
            " VALUES (?, 'mail', ?, ?, ?)",
            (draft.conversation_id, envelope.subject, draft.sender, draft.created_at),
        )
        conn.executemany(
            "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, ?, ?)",
            [
                (draft.conversation_id, handle, role, draft.created_at)
                for handle, role in {draft.sender: "from", **envelope.roles}.items()
            ],
        )
        pings = _pings(conn, draft, sorted(envelope.roles), urgent=urgent)
        return _delivered(conn, draft, attachments, pings, flag)


def require_mail_thread(
    conn: sqlite3.Connection, parent_id: str, sender: str
) -> tuple[Conversation, list[str]]:
    thread, _ = require_message(conn, parent_id, sender)
    if thread.kind != "mail":
        raise CallboardError(f"{parent_id} is not mail; reply with dm or group send", code="usage")
    recipients = [handle for handle in active_members(conn, thread.id) if handle != sender]
    if not recipients:
        raise CallboardError("mail thread has no active recipients", code="no_active_recipients")
    return thread, recipients


def reply_mail(
    conn: sqlite3.Connection,
    draft: Message,
    attachments: Sequence[Attachment] = (),
    *,
    urgent: bool,
    flag: AuditOutcome | None = None,
) -> Delivered:
    parent_id = draft.parent_id or ""
    with write(conn):
        thread, recipients = require_mail_thread(conn, parent_id, draft.sender)
        reply = replace(draft, conversation_id=thread.id, parent_id=parent_id)
        pings = _pings(conn, reply, recipients, urgent=urgent)
        return _delivered(conn, reply, attachments, pings, flag)
