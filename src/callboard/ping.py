import json
import math
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from callboard.bellhop_client import (
    COMMAND_SECONDS,
    TEXT_LIMIT,
    BellhopTimeout,
    Caller,
    Reply,
    call,
    error_code,
    error_message,
    parse_message,
    parse_status,
    warnings_of,
)
from callboard.errors import CallboardError
from callboard.models import SCREENING_WARNING, BellhopMessage, Invitation, PingState
from callboard.refs import INVITATION_ID
from callboard.store import invitation_with_current_receipt, write
from callboard.text import one_line, shortened, visible

MAX_PARALLEL = 8
CONFIRM_SECONDS = 5.0
WAKE_SECONDS = 10.0
REFRESH_WINDOW = timedelta(minutes=15)
ROUTINE_WARNINGS = (
    "not confirmed within ",
    "--confirm does not wait for a message that starts its agent",
)
REFUSED_CODES = frozenset({"target_not_found", "target_ambiguous", "no_route"})
READ_STATES = frozenset({"confirmed", "read"})
SUBJECT_LIMIT = 80
MISMATCH = (
    "callboard and bellhop may not match; callboard doctor --reping rings it again once they do"
)
OUTCOME_UNKNOWN = "the outcome is unknown; callboard doctor --reping settles it"
STATE_ORDER = "|pending|sending|sent|failed|confirmed|read|"


@dataclass(frozen=True)
class Ring:
    message_id: str
    recipient: str
    route: str
    level: str
    sender: str
    text: str
    session_only: bool = False


@dataclass(frozen=True)
class Rung:
    ring: Ring
    bellhop: BellhopMessage | None
    failed: bool
    warnings: tuple[str, ...]


def label(kind: str, name: str | None, subject: str | None) -> str:
    if kind == "group":
        return f"group {name}"
    if kind == "mail":
        if subject is None:
            return "mail"
        quoted = shortened(subject, SUBJECT_LIMIT).replace('"', '\\"')
        return f'mail "{quoted}"'
    return "dm"


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def ping_text(
    message_id: str, sender: str, where: str, body: str, attachments: int, *, inline: bool
) -> str:
    if inline:
        return f"callboard {message_id} {where} from {sender}: {visible(body)}"
    size = _count(len(body), "char")
    files = f", {_count(attachments, 'attachment')}" if attachments else ""
    return (
        f"callboard {message_id} {where} from {sender} ({size}{files});"
        f" read: callboard read {message_id}"
    )


def _warning_ping(message_id: str) -> str:
    return f"callboard {message_id}: {SCREENING_WARNING}; read: callboard read {message_id}"


def wakes(ring: Ring) -> bool:
    return not ring.session_only and ring.level in {"idle", "now"}


def confirm_seconds(remaining: float) -> float:
    return min(CONFIRM_SECONDS, max(0.0, math.floor((remaining - COMMAND_SECONDS) * 10) / 10))


def send_worst(ring: Ring, confirm: float) -> float:
    return COMMAND_SECONDS + max(confirm, WAKE_SECONDS if wakes(ring) else 0.0)


def send_arguments(ring: Ring, confirm: float = CONFIRM_SECONDS) -> list[str]:
    wake = ["--wake"] if wakes(ring) else []
    return [
        "send",
        *([] if ring.session_only else [ring.route]),
        "--urgency",
        ring.level,
        *wake,
        "--or-hold",
        "--from",
        ring.sender,
        "--key",
        f"{ring.message_id}:{ring.recipient}",
        "--confirm",
        f"{confirm:g}",
        "--json",
        *(["--", ring.route] if ring.session_only else []),
    ]


PENDING_MESSAGES = """SELECT r.message_id, r.recipient, r.ping, r.inline, p.route, m.sender, m.body,
  m.flagged,
  c.kind, c.name, CASE WHEN c.subject_flagged = 0 THEN c.subject END AS subject,
  (SELECT count(*) FROM attachments a WHERE a.message_id = m.id) AS attachments
FROM receipts r
JOIN messages m ON m.id = r.message_id
JOIN conversations c ON c.id = m.conversation_id
JOIN participants p ON p.handle = r.recipient
WHERE r.ping != 'none' AND r.ping_state = 'pending' AND r.bellhop_id IS NULL
  AND p.route IS NOT NULL AND p.pruned_at IS NULL"""


def _pending_messages(conn: sqlite3.Connection, ids: list[str] | None = None) -> list[Ring]:
    match = "" if ids is None else " AND r.message_id IN (SELECT value FROM json_each(?))"
    rows = conn.execute(
        PENDING_MESSAGES + match + " ORDER BY m.seq, r.recipient",
        () if ids is None else (json.dumps(ids),),
    )
    return [
        Ring(
            row["message_id"],
            row["recipient"],
            row["route"],
            row["ping"],
            row["sender"],
            _warning_ping(row["message_id"])
            if row["flagged"]
            else ping_text(
                row["message_id"],
                row["sender"],
                label(row["kind"], row["name"], row["subject"]),
                row["body"],
                row["attachments"],
                inline=bool(row["inline"]),
            ),
        )
        for row in rows
    ]


PENDING_INVITATIONS = (
    "SELECT id, session_id, sender, body FROM invitations"
    " WHERE ping_state = 'pending' AND bellhop_id IS NULL"
)


def _pending_invitations(conn: sqlite3.Connection, ids: list[str] | None = None) -> list[Ring]:
    match = "" if ids is None else " AND id IN (SELECT value FROM json_each(?))"
    rows = conn.execute(
        PENDING_INVITATIONS + match + " ORDER BY created_at, id",
        () if ids is None else (json.dumps(ids),),
    )
    return [
        Ring(
            row["id"],
            row["session_id"],
            row["session_id"],
            "idle",
            row["sender"],
            ping_text(row["id"], row["sender"], "invite", row["body"], 0, inline=False),
            session_only=True,
        )
        for row in rows
    ]


def pending_rings(conn: sqlite3.Connection, message_ids: Sequence[str] | None) -> list[Ring]:
    if message_ids is None:
        return [*_pending_messages(conn), *_pending_invitations(conn)]
    ordinary = [identifier for identifier in message_ids if not INVITATION_ID.fullmatch(identifier)]
    invites = [identifier for identifier in message_ids if INVITATION_ID.fullmatch(identifier)]
    return [
        *(_pending_messages(conn, ordinary) if ordinary else []),
        *(_pending_invitations(conn, invites) if invites else []),
    ]


def _held(ring: Ring, stored: BellhopMessage) -> bool:
    return stored.urgency == "hold" and ring.level != "hold"


def _same_session(message: object, identifier: str) -> bool:
    target = message.get("target") if isinstance(message, dict) else None
    return (
        isinstance(target, dict)
        and target.get("kind") == "session"
        and target.get("session_id") == identifier
    )


def _from_reply(ring: Ring, reply: Reply) -> Rung:
    message = reply.payload.get("message")
    stored = parse_message(message)
    who = f"ping {one_line(ring.recipient)} for {ring.message_id}"
    passed_on = tuple(
        f"{who}: bellhop send: {item}"
        for item in warnings_of(reply.payload)
        if not item.startswith(ROUTINE_WARNINGS)
    )
    if ring.session_only and stored is not None and not _same_session(message, ring.route):
        return Rung(ring, None, True, (f"{who}: bellhop resolved a different target", *passed_on))
    if reply.payload.get("status") == "ok":
        if stored is None:
            return Rung(ring, None, False, (f"{who}: bellhop send returned no message",))
        held = (
            (f"{who}: held by bellhop; no usable route for {ring.level}",)
            if _held(ring, stored)
            else ()
        )
        failed = (
            (f"{who}: bellhop send: {shortened(stored.detail or 'failed', TEXT_LIMIT)}",)
            if stored.state == "failed"
            else ()
        )
        return Rung(ring, stored, stored.state == "failed", (*held, *failed, *passed_on))
    reason = (f"{who}: bellhop send: {error_message(reply.payload)}", *passed_on)
    if stored is not None:
        return Rung(ring, stored, stored.state == "failed", reason)
    if error_code(reply.payload) == "usage":
        mismatch = f"{who}: bellhop send: {error_message(reply.payload)}; {MISMATCH}"
        return Rung(ring, None, False, (mismatch, *passed_on))
    return Rung(ring, None, error_code(reply.payload) in REFUSED_CODES, reason)


def ring_one(
    ring: Ring,
    caller: Caller,
    cancel: threading.Event | None = None,
    now: Callable[[], float] = time.monotonic,
) -> Rung:
    who = f"ping {one_line(ring.recipient)} for {ring.message_id}"
    confirm = confirm_seconds(caller.deadline - now())
    try:
        reply = call(
            caller,
            send_arguments(ring, confirm),
            stdin=ring.text,
            now=now,
            cancel=cancel,
            worst=send_worst(ring, confirm),
        )
    except BellhopTimeout as error:
        return Rung(ring, None, False, (f"{who}: {error}; {OUTCOME_UNKNOWN}",))
    except CallboardError as error:
        return Rung(ring, None, False, (f"{who}: {error}",))
    return _from_reply(ring, reply)


def ring_all(rings: Sequence[Ring], caller: Caller) -> list[Rung]:
    if not rings:
        return []
    cancel = threading.Event()
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(rings))) as pool:
        try:
            return list(pool.map(lambda ring: ring_one(ring, caller, cancel), rings))
        except BaseException:
            cancel.set()
            raise


def _state(rung: Rung) -> PingState | None:
    if rung.bellhop is not None:
        return rung.bellhop.state
    return "failed" if rung.failed else None


def _effective_ping(stored: BellhopMessage | None) -> str | None:
    return (
        stored.urgency if stored is not None and stored.urgency in {"hold", "idle", "now"} else None
    )


UPDATE_INVITATION = (
    "UPDATE invitations SET bellhop_id = coalesce(:bellhop_id, bellhop_id), ping_state = :state,"
    " effective_ping = coalesce(:effective_ping, effective_ping)"
    " WHERE id = :message_id"
    " AND instr(:order, '|' || ping_state || '|') <= instr(:order, '|' || :state || '|')"
)


def record(conn: sqlite3.Connection, rungs: Sequence[Rung], now: str) -> None:
    updates = [
        (
            INVITATION_ID.fullmatch(rung.ring.message_id) is not None,
            {
                "bellhop_id": rung.bellhop.id if rung.bellhop else None,
                "effective_ping": _effective_ping(rung.bellhop),
                "state": state,
                "read_at": now if rung.bellhop and rung.bellhop.state in READ_STATES else None,
                "message_id": rung.ring.message_id,
                "recipient": rung.ring.recipient,
                "order": STATE_ORDER,
            },
        )
        for rung in rungs
        if (state := _state(rung)) is not None
    ]
    if not updates:
        return
    with write(conn):
        conn.executemany(
            "UPDATE receipts SET bellhop_id = coalesce(:bellhop_id, bellhop_id),"
            " ping_state = :state,"
            " read_at = CASE WHEN inline = 1 AND read_at IS NULL THEN :read_at ELSE read_at END"
            " WHERE message_id = :message_id AND recipient = :recipient"
            " AND instr(:order, '|' || ping_state || '|') <= instr(:order, '|' || :state || '|')",
            [params for is_invitation, params in updates if not is_invitation],
        )
        conn.executemany(
            UPDATE_INVITATION, [params for is_invitation, params in updates if is_invitation]
        )


def ring_messages(
    conn: sqlite3.Connection, message_ids: Sequence[str] | None, caller: Caller, now: str
) -> tuple[int, list[str]]:
    rungs = ring_all(pending_rings(conn, message_ids), caller)
    record(conn, rungs, now)
    answered = [rung for rung in rungs if rung.bellhop is not None or rung.failed]
    return len(answered), [warning for rung in rungs for warning in rung.warnings]


def _cutoff(now: str) -> str:
    return (datetime.fromisoformat(now) - REFRESH_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")


REFRESHABLE = {
    "recipient": "SELECT DISTINCT r.bellhop_id FROM receipts r"
    " JOIN messages m ON m.id = r.message_id WHERE r.recipient = ?",
    "message": "SELECT DISTINCT r.bellhop_id FROM receipts r"
    " JOIN messages m ON m.id = r.message_id WHERE r.message_id = ?",
}
REFRESHABLE_FILTER = (
    " AND r.bellhop_id IS NOT NULL AND r.ping != 'hold'"
    " AND r.ping_state IN ('pending', 'sending', 'sent') AND m.created_at >= ?"
    " ORDER BY r.bellhop_id"
)


def _statuses(ids: Sequence[str], caller: Caller) -> tuple[dict[str, BellhopMessage], list[str]]:
    try:
        payload = call(caller, ["status", *ids, "--json"]).payload
        if payload.get("status") != "ok":
            return {}, [f"refreshing receipts: bellhop status: {error_message(payload)}"]
        return parse_status(payload), [
            f"refreshing receipts: bellhop status: {item}" for item in warnings_of(payload)
        ]
    except CallboardError as error:
        return {}, [f"refreshing receipts: {error}"]


def refresh_invitation(
    conn: sqlite3.Connection, item: Invitation, caller: Caller, now: str
) -> tuple[Invitation, list[str]]:
    if (
        item.bellhop_id is None
        or item.ping_state not in {"pending", "sending", "sent"}
        or item.created_at < _cutoff(now)
    ):
        return item, []
    found, warnings = _statuses([item.bellhop_id], caller)
    updated = found.get(item.bellhop_id)
    effective = _effective_ping(updated)
    if updated is not None and (
        updated.state != item.ping_state
        or (effective is not None and effective != item.effective_ping)
    ):
        with write(conn):
            conn.execute(
                UPDATE_INVITATION + " AND bellhop_id = :bellhop_id",
                {
                    "bellhop_id": updated.id,
                    "effective_ping": effective,
                    "state": updated.state,
                    "message_id": item.id,
                    "order": STATE_ORDER,
                },
            )
    return invitation_with_current_receipt(conn, item), warnings


def refresh(
    conn: sqlite3.Connection,
    scope: Literal["recipient", "message"],
    value: str,
    caller: Caller,
    now: str,
) -> list[str]:
    rows = conn.execute(REFRESHABLE[scope] + REFRESHABLE_FILTER, (value, _cutoff(now))).fetchall()
    ids = [row[0] for row in rows]
    if not ids:
        return []
    found, warnings = _statuses(ids, caller)
    if not found:
        return warnings
    with write(conn):
        conn.executemany(
            "UPDATE receipts SET ping_state = :state,"
            " read_at = CASE WHEN inline = 1 AND read_at IS NULL THEN :read_at ELSE read_at END"
            " WHERE bellhop_id = :id AND ping_state IN ('pending', 'sending', 'sent')"
            " AND instr(:order, '|' || ping_state || '|') <= instr(:order, '|' || :state || '|')",
            [
                {
                    "state": item.state,
                    "read_at": now if item.state in READ_STATES else None,
                    "id": item.id,
                    "order": STATE_ORDER,
                }
                for item in found.values()
            ],
        )
    return warnings
