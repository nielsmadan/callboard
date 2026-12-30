# ruff: noqa: S608 — SQL fragments are fixed and values are bound.
import json
import math
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from callboard.bellhop_client import (
    COMMAND_SECONDS,
    TEXT_LIMIT,
    BellhopDeadlineExpired,
    BellhopNotStarted,
    BellhopTimeout,
    Caller,
    Reply,
    arrival,
    call,
    error_code,
    error_message,
    parse_message,
    parse_status,
    require_ok,
    warnings_of,
)
from callboard.config import AwayGroupRingRule, Federation, Peer
from callboard.errors import CallboardError
from callboard.group_store import thread_hidden
from callboard.messages import exempt_pending_rings
from callboard.models import (
    SCREENING_WARNING,
    STAMP,
    WAITING_STATES,
    BellhopMessage,
    Emit,
    Invitation,
    PingState,
    WaitingRing,
    quiet,
)
from callboard.refs import INVITATION_ID, is_opencode_session_id
from callboard.store import (
    away_now,
    away_of,
    busy_at_most,
    clear_exact_opencode_holds,
    has_deletions,
    has_remote_away_rings,
    hold_away_rings,
    invitation_with_current_receipt,
    pinned_machine,
    read_transaction,
    write,
)
from callboard.text import (
    THREAD_SUBJECT_LIMIT,
    one_line,
    quoted,
    shortened,
    thread_subject,
    visible,
)

MAX_PARALLEL = 8
CONFIRM_SECONDS = 5.0
WAKE_SECONDS = 10.0
REFRESH_WINDOW = timedelta(minutes=15)
SETTLE_SECONDS = 2.0
ROUTINE_WARNINGS = (
    "not confirmed within ",
    "--confirm does not wait for a message that starts its agent",
)
REFUSED_CODES = frozenset({"target_not_found", "target_ambiguous", "no_route"})
SUBJECT_LIMIT = 80
MISMATCH = (
    "callboard and bellhop may not match; callboard doctor --reping rings it again once they do"
)
OUTCOME_UNKNOWN = (
    "the outcome is unknown; callboard doctor --reping resolves it while the message is unread"
)
STATE_ORDER = "|pending|sending|sent|failed|confirmed|read|"
NOT_BACKWARDS = "instr(:order, '|' || ping_state || '|') <= instr(:order, '|' || :state || '|')"
REMOTE_RING_LIMIT = 64
PENDING_RING = (
    "r.ping != 'none' AND r.ping_state = 'pending' AND r.bellhop_id IS NULL"
    " AND r.read_at IS NULL AND m.deleted_at IS NULL"
)
# A "read" that shows no arrival must never look like an inline text that arrived.
STORED_STATE = (
    "CASE WHEN :read_without_arrival AND inline = 1 AND (read_at IS NULL OR EXISTS (SELECT 1 FROM messages"
    " AS gone WHERE gone.id = receipts.message_id AND gone.deleted_at IS NOT NULL))"
    " THEN ping_state ELSE :state END"
)
CURRENT_ADMISSION = """(NOT EXISTS (
    SELECT 1 FROM group_posts AS gp JOIN group_instances AS gi ON gi.id = gp.instance_id
    WHERE gp.message_id = r.message_id AND gi.shared
  ) OR EXISTS (
    SELECT 1 FROM group_posts AS gp
    JOIN group_post_audience AS ga ON ga.message_id = gp.message_id AND ga.handle = r.recipient
    JOIN group_memberships AS gm ON gm.instance_id = gp.instance_id AND gm.handle = ga.handle
    WHERE gp.message_id = r.message_id AND gm.active AND gm.revision = ga.revision
  ))"""
RING_THREAD = f"""m.thread_id,
  {thread_hidden(thread="m.thread_id", handle="r.recipient")} AS thread_hidden"""
LOCAL_ROOT_BODY = """CASE WHEN t.flagged = 0 AND t.deleted_at IS NULL AND NOT EXISTS (
    SELECT 1 FROM message_origins AS ro WHERE ro.message_id = t.id AND ro.relay_peer IS NOT NULL
  ) THEN t.body END AS root_body"""
REMOTE_PENDING = f"""SELECT r.message_id, r.recipient, r.ping, p.route,
  bg.native_route AS guard_native_route, m.sender,
  m.flagged, c.kind, c.name, CASE WHEN c.subject_flagged = 0 THEN c.subject END AS subject,
  o.relay_peer, o.machine AS author_machine, {RING_THREAD}, NULL AS root_body
FROM receipts AS r
CROSS JOIN message_origins AS o ON o.message_id = r.message_id
CROSS JOIN participants AS p ON p.handle = r.recipient
LEFT JOIN binding_guard AS bg ON bg.handle = p.handle
CROSS JOIN messages AS m ON m.id = r.message_id
CROSS JOIN conversations AS c ON c.id = m.conversation_id
WHERE {PENDING_RING}
  AND p.route IS NOT NULL AND p.peer IS NULL AND p.kind = 'agent'
  AND p.pruned_at IS NULL
  AND {CURRENT_ADMISSION}"""


@dataclass(frozen=True)
class AwayPolicy:
    rules: tuple[AwayGroupRingRule, ...] = ()
    reload: Callable[[], Sequence[AwayGroupRingRule]] | None = None


NO_AWAY_POLICY = AwayPolicy()


@dataclass(frozen=True)
class Ring:
    message_id: str
    recipient: str
    route: str
    level: str
    sender: str
    text: str
    exact_session: bool = False
    invitation: bool = False
    allow_wake: bool = True
    remote: bool = False

    def __post_init__(self) -> None:
        if self.invitation and not self.exact_session:
            raise ValueError("invitation rings require exact_session=True")
        if self.invitation and self.remote:
            raise ValueError("invitation rings cannot be remote")
        if self.invitation and self.level == "hold":
            raise ValueError("invitation rings do not support hold")


@dataclass(frozen=True)
class Rung:
    ring: Ring
    bellhop: BellhopMessage | None
    failed: bool
    warnings: tuple[str, ...]
    attempted: bool = True


def label(kind: str, name: str | None, subject: str | None) -> str:
    if kind == "group":
        return f"group {name}"
    if kind == "mail":
        if subject is None:
            return "mail"
        return f"mail {quoted(subject, SUBJECT_LIMIT)}"
    return "dm"


@dataclass(frozen=True)
class Place:
    label: str
    read_command: str


def placed(message_id: str, where: str, *, thread_id: str | None, subject: str | None) -> Place:
    if thread_id is None:
        return Place(where, f"callboard read {message_id}")
    named = "thread" if subject is None else f"thread {quoted(subject, THREAD_SUBJECT_LIMIT)}"
    return Place(f"{named} in {where}", f"callboard thread {thread_id}")


def _ring_place(row: sqlite3.Row) -> Place:
    hidden = bool(row["thread_hidden"])
    body = None if hidden else row["root_body"]
    return placed(
        row["message_id"],
        label(row["kind"], row["name"], row["subject"]),
        thread_id=None if hidden else row["thread_id"],
        subject=None if body is None else thread_subject(body),
    )


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def ping_text(
    message_id: str, sender: str, place: Place, body: str, attachments: int, *, inline: bool
) -> str:
    if inline:
        return f"callboard {message_id} {place.label} from {sender}: {visible(body)}"
    size = _count(len(body), "char")
    files = f", {_count(attachments, 'attachment')}" if attachments else ""
    return (
        f"callboard {message_id} {place.label} from {sender} ({size}{files});"
        f" read: {place.read_command}"
    )


def _warning_ping(message_id: str) -> str:
    return f"callboard {message_id}: {SCREENING_WARNING}; read: callboard read {message_id}"


def wakes(ring: Ring) -> bool:
    return not ring.exact_session and ring.allow_wake and ring.level in {"idle", "now"}


def confirm_seconds(remaining: float) -> float:
    return min(CONFIRM_SECONDS, max(0.0, math.floor((remaining - COMMAND_SECONDS) * 10) / 10))


def send_worst(ring: Ring, confirm: float) -> float:
    return COMMAND_SECONDS + max(confirm, WAKE_SECONDS if wakes(ring) else 0.0)


def send_arguments(ring: Ring, confirm: float = CONFIRM_SECONDS) -> list[str]:
    common = [
        "--from",
        "callboard-federation" if ring.remote else ring.sender,
        "--key",
        f"{ring.message_id}:{ring.recipient}",
        "--confirm",
        f"{confirm:g}",
        "--json",
    ]
    if ring.exact_session:
        if ring.level == "hold":
            raise ValueError("exact_session rings do not support hold")
        return ["send", "--session-only", "--urgency", ring.level, *common, "--", ring.route]
    wake = ["--wake"] if wakes(ring) else []
    return ["send", ring.route, "--urgency", ring.level, *wake, "--or-hold", *common]


def _is_exact_opencode(row: sqlite3.Row) -> bool:
    route = row["route"]
    return (
        isinstance(route, str)
        and row["guard_native_route"] == route
        and is_opencode_session_id(route)
    )


PENDING_MESSAGE_QUERY = f"""SELECT r.message_id, r.recipient, r.ping, r.inline, p.route,
  bg.native_route AS guard_native_route, m.sender, m.body,
  m.flagged, c.kind, c.name, CASE WHEN c.subject_flagged = 0 THEN c.subject END AS subject,
  {RING_THREAD}, {LOCAL_ROOT_BODY},
  (SELECT count(*) FROM attachments a WHERE a.message_id = m.id) AS attachments
FROM receipts r
JOIN messages m ON m.id = r.message_id
JOIN conversations c ON c.id = m.conversation_id
LEFT JOIN messages AS t ON t.id = m.thread_id
JOIN participants p ON p.handle = r.recipient
LEFT JOIN binding_guard AS bg ON bg.handle = p.handle
LEFT JOIN message_origins o ON o.message_id = m.id
WHERE {PENDING_RING} AND o.relay_peer IS NULL
  AND p.route IS NOT NULL AND p.peer IS NULL AND p.pruned_at IS NULL
  AND {CURRENT_ADMISSION}"""


def _message_ring(row: sqlite3.Row) -> Ring:
    return Ring(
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
            _ring_place(row),
            row["body"],
            row["attachments"],
            inline=bool(row["inline"]),
        ),
        exact_session=_is_exact_opencode(row),
    )


def _pending_rows(conn: sqlite3.Connection, message_ids: Sequence[str] | None) -> sqlite3.Cursor:
    return conn.execute(
        PENDING_MESSAGE_QUERY + " AND (:all OR r.message_id IN (SELECT value FROM json_each(:ids)))"
        " ORDER BY m.seq, r.recipient",
        {"all": message_ids is None, "ids": json.dumps(message_ids or [])},
    )


def _pending_messages(conn: sqlite3.Connection, message_ids: Sequence[str] | None) -> list[Ring]:
    return [_message_ring(row) for row in _pending_rows(conn, message_ids)]


PENDING_INVITATIONS = (
    "SELECT id, session_id, sender, body FROM invitations"
    " WHERE ping_state = 'pending' AND bellhop_id IS NULL AND read_at IS NULL"
)


def _invitation_ring(row: sqlite3.Row) -> Ring:
    return Ring(
        row["id"],
        row["session_id"],
        row["session_id"],
        "idle",
        row["sender"],
        ping_text(
            row["id"],
            row["sender"],
            placed(row["id"], "invite", thread_id=None, subject=None),
            row["body"],
            0,
            inline=False,
        ),
        exact_session=True,
        invitation=True,
    )


def _pending_invitations(conn: sqlite3.Connection, ids: list[str] | None = None) -> list[Ring]:
    match = "" if ids is None else " AND id IN (SELECT value FROM json_each(?))"
    rows = conn.execute(
        PENDING_INVITATIONS + match + " ORDER BY created_at, id",
        () if ids is None else (json.dumps(ids),),
    )
    return [_invitation_ring(row) for row in rows]


def _fetch_pending_message(
    conn: sqlite3.Connection, message_id: str, recipient: str
) -> sqlite3.Row | None:
    with closing(
        conn.execute(
            PENDING_MESSAGE_QUERY + " AND r.message_id = :message_id AND r.recipient = :recipient",
            {"message_id": message_id, "recipient": recipient},
        )
    ) as cursor:
        row: sqlite3.Row | None = cursor.fetchone()
    return row


def _refresh_hold(
    conn: sqlite3.Connection,
    message_id: str,
    row: sqlite3.Row,
    now: str,
    fetch: Callable[[], sqlite3.Row | None],
    away_rules: Sequence[AwayGroupRingRule] = (),
) -> sqlite3.Row | None:
    recipient = row["recipient"]
    if row["ping"] in {"idle", "now"} and away_of(conn, [recipient], now):
        if row["ping"] == "idle":
            with read_transaction(conn):
                refreshed = fetch()
                if refreshed is None:
                    return None
                if refreshed["ping"] == "idle" and (message_id, recipient) in exempt_pending_rings(
                    conn, [message_id], [recipient], away_rules
                ):
                    return refreshed
        with write(conn):
            exempt = exempt_pending_rings(conn, [message_id], [recipient], away_rules)
            hold_away_rings(conn, [message_id], now, recipients=[recipient], exempt=exempt)
        if (message_id, recipient) not in exempt:
            clear_exact_opencode_holds(conn, [message_id], recipients=[recipient])
        return fetch()
    if row["ping"] == "hold" and _is_exact_opencode(row):
        clear_exact_opencode_holds(conn, [message_id], recipients=[recipient])
        return fetch()
    return row


def _recheck_ring(
    conn: sqlite3.Connection,
    ring: Ring,
    now: str,
    away: AwayPolicy = NO_AWAY_POLICY,
) -> Ring | Rung | None:
    if ring.invitation:
        with closing(
            conn.execute(PENDING_INVITATIONS + " AND id = ?", (ring.message_id,))
        ) as cursor:
            row = cursor.fetchone()
        return None if row is None else _invitation_ring(row)
    row = _fetch_pending_message(conn, ring.message_id, ring.recipient)
    if row is None:
        return None
    current_rules: Sequence[AwayGroupRingRule] = () if away.reload is not None else away.rules
    if (
        away.rules
        and away.reload is not None
        and row["ping"] in {"idle", "now"}
        and away_of(conn, [ring.recipient], now)
    ):
        try:
            current_rules = away.reload()
        except CallboardError as error:
            return Rung(_message_ring(row), None, False, (str(error),), attempted=False)
        row = _fetch_pending_message(conn, ring.message_id, ring.recipient)
        if row is None:
            return None
    row = _refresh_hold(
        conn,
        ring.message_id,
        row,
        now,
        lambda: _fetch_pending_message(conn, ring.message_id, ring.recipient),
        current_rules,
    )
    return None if row is None else _message_ring(row)


def pending_rings(conn: sqlite3.Connection, message_ids: Sequence[str] | None) -> list[Ring]:
    if message_ids is None:
        return [*_pending_messages(conn, None), *_pending_invitations(conn)]
    ordinary = [identifier for identifier in message_ids if not INVITATION_ID.fullmatch(identifier)]
    invites = [identifier for identifier in message_ids if INVITATION_ID.fullmatch(identifier)]
    return [
        *(_pending_messages(conn, ordinary) if ordinary else []),
        *(_pending_invitations(conn, invites) if invites else []),
    ]


def _remote_level(ping: str, *, allow_interrupt: bool) -> str:
    if ping == "hold":
        return "hold"
    return "now" if ping == "now" and allow_interrupt else "idle"


def _remote_ring(row: sqlite3.Row, peer: Peer) -> Ring:
    message_id = row["message_id"]
    place = _ring_place(row)
    sender = row["sender"]
    if "/" not in sender:
        sender = f"{row['author_machine']}/{sender}"
    warning = f"; {SCREENING_WARNING}" if row["flagged"] else ""
    return Ring(
        message_id,
        row["recipient"],
        row["route"],
        _remote_level(row["ping"], allow_interrupt=peer.allow_interrupt),
        sender,
        (
            f"callboard {message_id} remote {place.label} from {sender}{warning};"
            f" read: {place.read_command}"
        ),
        exact_session=_is_exact_opencode(row),
        allow_wake=peer.allow_wake,
        remote=True,
    )


def _held(ring: Ring, stored: BellhopMessage) -> bool:
    return stored.urgency == "hold" and ring.level != "hold"


def _same_session(message: object, identifier: str) -> bool:
    target = message.get("target") if isinstance(message, dict) else None
    return (
        isinstance(target, dict)
        and target.get("kind") == "session"
        and target.get("session_id") == identifier
    )


def _same_opencode_session(message: object, identifier: str) -> bool:
    target = message.get("target") if isinstance(message, dict) else None
    return (
        _same_session(message, identifier)
        and isinstance(target, dict)
        and target.get("harness") == "opencode"
        and target.get("agent") is None
    )


def _ring_subject(ring: Ring) -> str:
    return f"{one_line(ring.recipient)} ({ring.message_id})"


def _stored_note(ring: Ring) -> str:
    if ring.message_id.startswith("delete:"):
        return ""
    return "; invitation stored" if ring.invitation else "; message stored"


def _ring_line(status: str, ring: Ring, detail: str, *, note_stored: bool = False) -> str:
    note = _stored_note(ring) if note_stored else ""
    return f"{status} for {_ring_subject(ring)}{note}: {detail}"


def _ring_warnings(status: str, ring: Ring, items: Sequence[str]) -> tuple[str, ...]:
    target = _ring_subject(ring)
    return tuple(f"{status} for {target}; warning: {item}" for item in items)


def _from_error_reply(
    ring: Ring,
    reply: Reply,
    stored: BellhopMessage | None,
    raw_warnings: tuple[str, ...],
) -> Rung:
    detail = f"bellhop send: {error_message(reply.payload)}"
    if stored is not None:
        if stored.state == "failed":
            return Rung(
                ring,
                stored,
                True,
                (
                    _ring_line("ring failed", ring, detail, note_stored=True),
                    *_ring_warnings("ring failed", ring, raw_warnings),
                ),
            )
        return Rung(
            ring,
            stored,
            False,
            (
                _ring_line(
                    f"ring outcome unclear (bellhop state {stored.state})",
                    ring,
                    detail,
                    note_stored=True,
                ),
                *_ring_warnings("ring outcome unclear", ring, raw_warnings),
            ),
        )
    code = error_code(reply.payload)
    if code == "usage":
        return Rung(
            ring,
            None,
            False,
            (
                _ring_line("ring not sent", ring, f"{detail}; {MISMATCH}", note_stored=True),
                *_ring_warnings("ring not sent", ring, raw_warnings),
            ),
        )
    if code in REFUSED_CODES:
        return Rung(
            ring,
            None,
            True,
            (
                _ring_line("ring failed", ring, detail, note_stored=True),
                *_ring_warnings("ring failed", ring, raw_warnings),
            ),
        )
    return Rung(
        ring,
        None,
        False,
        (
            _ring_line("ring outcome unclear", ring, detail, note_stored=True),
            *_ring_warnings("ring outcome unclear", ring, raw_warnings),
        ),
    )


def _expected_target(ring: Ring, message: object) -> bool:
    if ring.invitation:
        return _same_session(message, ring.route)
    if ring.exact_session:
        return _same_opencode_session(message, ring.route)
    return True


def _from_reply(ring: Ring, reply: Reply) -> Rung:
    message = reply.payload.get("message")
    stored = parse_message(message)
    raw_warnings = tuple(
        item for item in warnings_of(reply.payload) if not item.startswith(ROUTINE_WARNINGS)
    )
    if stored is not None and not _expected_target(ring, message):
        return Rung(
            ring,
            None,
            True,
            (
                _ring_line(
                    "ring failed", ring, "bellhop resolved a different target", note_stored=True
                ),
                *_ring_warnings("ring failed", ring, raw_warnings),
            ),
        )
    if reply.payload.get("status") != "ok":
        return _from_error_reply(ring, reply, stored, raw_warnings)
    if stored is None:
        return Rung(
            ring,
            None,
            False,
            (
                _ring_line(
                    "ring outcome unclear",
                    ring,
                    "bellhop send returned no message",
                    note_stored=True,
                ),
                *_ring_warnings("ring outcome unclear", ring, raw_warnings),
            ),
        )
    held = (
        (_ring_line("ring held by bellhop", ring, f"no usable route for {ring.level}"),)
        if _held(ring, stored)
        else ()
    )
    if stored.state == "failed":
        detail = f"bellhop send: {shortened(stored.detail or 'failed', TEXT_LIMIT)}"
        return Rung(
            ring,
            stored,
            True,
            (
                *held,
                _ring_line("ring failed", ring, detail, note_stored=True),
                *_ring_warnings("ring failed", ring, raw_warnings),
            ),
        )
    handed = f"ring handed to bellhop ({stored.state})"
    return Rung(ring, stored, False, (*held, *_ring_warnings(handed, ring, raw_warnings)))


def ring_one(
    ring: Ring,
    caller: Caller,
    cancel: threading.Event | None = None,
    now: Callable[[], float] = time.monotonic,
) -> Rung:
    if ring.exact_session and ring.level == "hold":
        return Rung(
            ring,
            None,
            True,
            (
                _ring_line(
                    "ring failed",
                    ring,
                    "exact session routes do not support hold",
                    note_stored=True,
                ),
            ),
            attempted=False,
        )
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
        return Rung(
            ring,
            None,
            False,
            (
                _ring_line(
                    "ring outcome unclear", ring, f"{error}; {OUTCOME_UNKNOWN}", note_stored=True
                ),
            ),
        )
    except (BellhopDeadlineExpired, BellhopNotStarted) as error:
        return Rung(
            ring,
            None,
            False,
            (_ring_line("ring not sent", ring, str(error), note_stored=True),),
            attempted=False,
        )
    except CallboardError as error:
        return Rung(
            ring,
            None,
            False,
            (_ring_line("ring outcome unclear", ring, str(error), note_stored=True),),
        )
    return _from_reply(ring, reply)


def _state(rung: Rung) -> PingState | None:
    if rung.bellhop is not None:
        return rung.bellhop.state
    return "failed" if rung.failed else None


def _read_without_arrival(message: BellhopMessage | None) -> bool:
    return message is not None and message.state == "read" and arrival(message) != "arrived"


def _effective_ping(stored: BellhopMessage | None) -> str | None:
    return (
        stored.urgency if stored is not None and stored.urgency in {"hold", "idle", "now"} else None
    )


UPDATE_INVITATION = (
    "UPDATE invitations SET bellhop_id = coalesce(:bellhop_id, bellhop_id), ping_state = :state,"
    " effective_ping = coalesce(:effective_ping, effective_ping)"
    " WHERE id = :message_id"
    f" AND {NOT_BACKWARDS}"
)
UPDATE_INVITATION_RECORD = (
    "UPDATE invitations SET bellhop_id = :bellhop_id, ping_state = :state,"
    " effective_ping = coalesce(:effective_ping, effective_ping)"
    " WHERE id = :message_id"
    " AND ((bellhop_id IS NULL AND :bellhop_id IS NOT NULL)"
    f" OR (bellhop_id IS :bellhop_id AND {NOT_BACKWARDS}))"
)


def record(conn: sqlite3.Connection, rungs: Sequence[Rung], now: str) -> set[tuple[str, str]]:
    updates = [
        (
            rung.ring.invitation,
            {
                "bellhop_id": rung.bellhop.id if rung.bellhop else None,
                "effective_ping": _effective_ping(rung.bellhop),
                "state": state,
                "read_without_arrival": _read_without_arrival(rung.bellhop),
                "ping": rung.ring.level if rung.ring.remote else None,
                "submitted_at": now if rung.ring.remote and rung.bellhop else None,
                "read_at": (now if rung.bellhop and arrival(rung.bellhop) == "arrived" else None),
                "message_id": rung.ring.message_id,
                "recipient": rung.ring.recipient,
                "route": rung.ring.route,
                "order": STATE_ORDER,
            },
        )
        for rung in rungs
        if (state := _state(rung)) is not None
    ]
    deferred = [
        (rung.ring.message_id, rung.ring.recipient)
        for rung in rungs
        if rung.ring.remote and rung.attempted and _state(rung) is None
    ]
    if not updates and not deferred:
        return set()
    waiting_messages = [
        params["message_id"]
        for is_invitation, params in updates
        if not is_invitation
        and params["bellhop_id"] is not None
        and params["state"] in WAITING_STATES
    ]
    anonymous_read: set[tuple[str, str]] = set()
    with write(conn):
        if waiting_messages:
            anonymous_read = {
                (str(row["message_id"]), str(row["recipient"]))
                for row in conn.execute(
                    "SELECT message_id, recipient FROM receipts"
                    " WHERE message_id IN (SELECT value FROM json_each(:messages))"
                    " AND inline = 1 AND read_at IS NOT NULL AND holder_route IS NULL",
                    {"messages": json.dumps(waiting_messages)},
                )
            }
        conn.executemany(
            "UPDATE receipts SET bellhop_id = :bellhop_id,"
            " holder_route = CASE WHEN read_at IS NULL"
            " OR (inline = 1 AND holder_route IS NULL AND :bellhop_id IS NOT NULL"
            " AND :state != 'failed' AND NOT :read_without_arrival) THEN :route"
            " ELSE holder_route END,"
            " bellhop_submitted_at = coalesce(bellhop_submitted_at, :submitted_at),"
            f" ping_state = {STORED_STATE}, ping = CASE WHEN EXISTS (SELECT 1 FROM messages"
            " WHERE id = :message_id AND deleted_at IS NOT NULL) THEN ping"
            " ELSE coalesce(:ping, ping) END,"
            " read_at = CASE WHEN inline = 1 AND read_at IS NULL THEN :read_at ELSE read_at END"
            " WHERE message_id = :message_id AND recipient = :recipient"
            " AND ((bellhop_id IS NULL AND :bellhop_id IS NOT NULL)"
            f" OR (bellhop_id IS :bellhop_id AND {NOT_BACKWARDS}))",
            [params for is_invitation, params in updates if not is_invitation],
        )
        conn.executemany(
            UPDATE_INVITATION_RECORD,
            [params for is_invitation, params in updates if is_invitation],
        )
        conn.executemany(
            "UPDATE receipts SET remote_ring_deferrals = remote_ring_deferrals + 1"
            " WHERE message_id = ? AND recipient = ?"
            " AND ping_state = 'pending' AND bellhop_id IS NULL",
            deferred,
        )
    return anonymous_read


def _hold_away(
    conn: sqlite3.Connection,
    message_ids: Sequence[str] | None,
    now: str,
    away_rules: Sequence[AwayGroupRingRule] = (),
    *,
    remote_only: bool = False,
) -> None:
    if has_remote_away_rings(conn, now) if remote_only else away_now(conn, now):
        with write(conn):
            away = list(away_now(conn, now))
            exempt = (
                frozenset()
                if remote_only
                else exempt_pending_rings(conn, message_ids, away, away_rules)
            )
            hold_away_rings(conn, message_ids, now, exempt=exempt, remote_only=remote_only)


def _due_rings(
    conn: sqlite3.Connection,
    message_ids: Sequence[str] | None,
    now: str,
    away_rules: Sequence[AwayGroupRingRule] = (),
) -> list[Ring]:
    _hold_away(conn, message_ids, now, away_rules)
    clear_exact_opencode_holds(conn, message_ids)
    return pending_rings(conn, message_ids)


def _store_states(
    conn: sqlite3.Connection,
    found: Sequence[BellhopMessage],
    now: str,
    *,
    clear_holder: bool | Collection[str] = False,
) -> None:
    conn.executemany(
        f"UPDATE receipts SET ping_state = {STORED_STATE},"
        " holder_route = CASE WHEN :clear_holder"
        " AND (:read_without_arrival OR :state = 'failed') AND inline = 1"
        " THEN NULL ELSE holder_route END,"
        " read_at = CASE WHEN inline = 1 AND read_at IS NULL THEN :read_at ELSE read_at END"
        " WHERE bellhop_id = :id AND ping_state IN ('pending', 'sending', 'sent')"
        f" AND {NOT_BACKWARDS}",
        [
            {
                "state": item.state,
                "read_without_arrival": _read_without_arrival(item),
                "clear_holder": (
                    clear_holder if isinstance(clear_holder, bool) else item.id in clear_holder
                ),
                "read_at": now if arrival(item) == "arrived" else None,
                "id": item.id,
                "order": STATE_ORDER,
            }
            for item in found
        ],
    )
    cleared = [
        (item.id, item.id)
        for item in found
        if (clear_holder if isinstance(clear_holder, bool) else item.id in clear_holder)
        and (_read_without_arrival(item) or item.state == "failed")
    ]
    if cleared and has_deletions(conn):
        conn.executemany(
            "UPDATE deletion_recipients SET holder_route = NULL"
            " WHERE bellhop_copy = ?"
            " AND (notice IS NULL OR notice IN ('pending', 'uncertain'))"
            " AND EXISTS (SELECT 1 FROM receipts AS r"
            " WHERE r.message_id = deletion_recipients.message_id"
            " AND r.recipient = deletion_recipients.recipient"
            " AND r.bellhop_id = ? AND r.holder_route IS NULL)",
            cleared,
        )


def _record_settled(
    conn: sqlite3.Connection,
    rings: Sequence[WaitingRing],
    found: Mapping[str, BellhopMessage],
    now: str,
    *,
    clear_holder: bool | Collection[str] = False,
    busy_seconds: float = SETTLE_SECONDS,
) -> None:
    answered = [(ring, found[ring.bellhop_id]) for ring in rings if ring.bellhop_id in found]
    if not answered:
        return
    with busy_at_most(conn, busy_seconds), write(conn):
        _store_states(
            conn,
            [item for ring, item in answered if not INVITATION_ID.fullmatch(ring.message_id)],
            now,
            clear_holder=clear_holder,
        )
        conn.executemany(
            UPDATE_INVITATION + " AND bellhop_id = :bellhop_id",
            [
                {
                    "state": item.state,
                    "bellhop_id": item.id,
                    "effective_ping": None,
                    "message_id": ring.message_id,
                    "order": STATE_ORDER,
                }
                for ring, item in answered
                if INVITATION_ID.fullmatch(ring.message_id)
            ],
        )


def settle(
    conn: sqlite3.Connection,
    rings: Sequence[WaitingRing],
    caller: Caller,
    now: str,
    trace: Emit,
    *,
    clear_holder: bool | Collection[str] = False,
) -> None:
    if not rings:
        return
    ids = [ring.bellhop_id for ring in rings]
    cap = min(caller.budget, SETTLE_SECONDS) if caller.budget > 0 else SETTLE_SECONDS
    within = replace(
        caller,
        deadline=min(caller.deadline, time.monotonic() + cap),
        budget=min(caller.budget, SETTLE_SECONDS),
    )
    found: dict[str, BellhopMessage] = {}
    error: str | None = None
    unsupported = False
    try:
        reply = call(within, ["settle", *ids, "--json"], worst=0)
        unsupported = error_code(reply.payload) == "usage"
        if not unsupported:
            found = parse_status(require_ok(reply, "settle"), "settle")
            remaining = max(0.0, within.deadline - time.monotonic())
            _record_settled(
                conn, rings, found, now, clear_holder=clear_holder, busy_seconds=remaining
            )
    except (CallboardError, sqlite3.Error) as failure:
        error = str(failure)
    trace(
        "settle",
        messages=[ring.message_id for ring in rings],
        bellhop_ids=ids,
        states=[found[item].state if item in found else None for item in ids] if found else None,
        unsupported=unsupported or None,
        error=error,
    )


READ_WHILE_SENDING = """SELECT message_id, recipient, bellhop_id FROM receipts
WHERE message_id IN (SELECT value FROM json_each(:messages)) AND read_at IS NOT NULL
  AND bellhop_id IN (SELECT value FROM json_each(:rings))
  AND ping_state IN (SELECT value FROM json_each(:states))
UNION ALL
SELECT id, session_id, bellhop_id FROM invitations
WHERE id IN (SELECT value FROM json_each(:messages)) AND read_at IS NOT NULL
  AND bellhop_id IN (SELECT value FROM json_each(:rings))
  AND ping_state IN (SELECT value FROM json_each(:states))"""


def _read_while_sending(conn: sqlite3.Connection, rungs: Sequence[Rung]) -> list[WaitingRing]:
    sent = [rung for rung in rungs if rung.bellhop and rung.bellhop.state in WAITING_STATES]
    if not sent:
        return []
    rows = conn.execute(
        READ_WHILE_SENDING,
        {
            "messages": json.dumps([rung.ring.message_id for rung in sent]),
            "rings": json.dumps([rung.bellhop.id for rung in sent if rung.bellhop]),
            "states": json.dumps(sorted(WAITING_STATES)),
        },
    )
    return [WaitingRing(row["message_id"], row["recipient"], row["bellhop_id"]) for row in rows]


def ring_messages(
    conn: sqlite3.Connection,
    message_ids: Sequence[str] | None,
    caller: Caller,
    now: str,
    trace: Emit = quiet,
    *,
    away: AwayPolicy = NO_AWAY_POLICY,
) -> tuple[int, list[str]]:
    return _ring_and_record(
        conn,
        _due_rings(conn, message_ids, now, away.rules),
        lambda ring: _recheck_ring(conn, ring, now, away),
        caller,
        now,
        trace,
    )


def ring_remote_messages(
    conn: sqlite3.Connection,
    federation: Federation,
    caller: Caller,
    now: str,
    *,
    reload: Callable[[], Federation | None] | None = None,
    trace: Emit = quiet,
) -> tuple[int, list[str]]:
    policies = {peer.name: peer for peer in federation.peers}
    if not policies or pinned_machine(conn) != federation.machine:
        return 0, []
    _hold_away(conn, None, now, remote_only=True)
    clear_exact_opencode_holds(conn, None)
    rows = conn.execute(
        REMOTE_PENDING + " AND o.relay_peer IN (SELECT value FROM json_each(?))"
        " ORDER BY r.remote_ring_deferrals, r.rowid LIMIT ?",
        (json.dumps(list(policies)), REMOTE_RING_LIMIT),
    ).fetchall()

    def prepare(row: sqlite3.Row) -> Ring | Rung | None:
        sender = row["relay_peer"]
        try:
            current = reload() if reload is not None else federation
        except CallboardError as error:
            ring = _remote_ring(row, policies[sender])
            return Rung(ring, None, False, (str(error),), attempted=False)
        if current is None or current.machine != federation.machine:
            return None
        peer = next((peer for peer in current.peers if peer.name == sender), None)
        if peer is None:
            return None

        def fetch_remote() -> sqlite3.Row | None:
            with closing(
                conn.execute(
                    REMOTE_PENDING
                    + " AND r.message_id = ? AND r.recipient = ? AND o.relay_peer = ?"
                    " AND EXISTS (SELECT 1 FROM meta WHERE key = 'federation_machine' AND value = ?)",
                    (row["message_id"], row["recipient"], sender, current.machine),
                )
            ) as cursor:
                found: sqlite3.Row | None = cursor.fetchone()
            return found

        current_row = fetch_remote()
        if current_row is None:
            return None
        current_row = _refresh_hold(conn, row["message_id"], current_row, now, fetch_remote)
        return None if current_row is None else _remote_ring(current_row, peer)

    return _ring_and_record(conn, rows, prepare, caller, now, trace)


def _run_batch[T](
    items: Sequence[T],
    prepare: Callable[[T], Ring | Rung | None],
    send: Callable[[Ring, threading.Event], Rung],
) -> list[Rung]:
    cancel = threading.Event()
    limit = min(MAX_PARALLEL, len(items))
    results: dict[int, Rung] = {}
    in_flight: dict[Future[Rung], int] = {}
    pending = iter(enumerate(items))
    exhausted = False
    with ThreadPoolExecutor(max_workers=limit) as pool:
        try:
            while not exhausted or in_flight:
                while not exhausted and len(in_flight) < limit:
                    nxt = next(pending, None)
                    if nxt is None:
                        exhausted = True
                        break
                    index, item = nxt
                    ready = prepare(item)
                    if ready is None:
                        continue
                    if isinstance(ready, Rung):
                        results[index] = ready
                        continue
                    in_flight[pool.submit(send, ready, cancel)] = index
                if not in_flight:
                    break
                done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in done:
                    index = in_flight.pop(future)
                    results[index] = future.result()
        except BaseException:
            cancel.set()
            for future in in_flight:
                future.cancel()
            raise
    return [results[index] for index in sorted(results)]


def _ring_and_record[T](
    conn: sqlite3.Connection,
    items: Sequence[T],
    prepare: Callable[[T], Ring | Rung | None],
    caller: Caller,
    now: str,
    trace: Emit,
) -> tuple[int, list[str]]:
    if not items:
        return 0, []
    rungs = _run_batch(items, prepare, lambda ring, cancel: ring_one(ring, caller, cancel))
    recorded: set[tuple[str, str]] | None = record(conn, rungs, now)
    anonymous_read = recorded or set()
    waiting = _read_while_sending(conn, rungs)
    clear_holders = {
        ring.bellhop_id for ring in waiting if (ring.message_id, ring.recipient) in anonymous_read
    }
    settle(conn, waiting, caller, now, trace, clear_holder=clear_holders)
    answered = [rung for rung in rungs if rung.bellhop is not None or rung.failed]
    return len(answered), [warning for rung in rungs for warning in rung.warnings]


NOTICE_WINDOW = timedelta(days=7)
NOTICE_SENDER = "callboard"
KEY_MISMATCH = "is already stored for"
NOTICE_ROWS = """SELECT d.message_id, d.recipient, d.holder_route, d.notice, d.notice_detail,
  m.deleted_at,
  p.route, bg.native_route AS guard_native_route,
  p.kind = 'agent' AND p.peer IS NULL AND p.pruned_at IS NULL AS reachable,
  a.attention = 'mute' AS muted, live.id IS NULL AS gone,
  c.kind = 'group' AND a.handle IS NULL AS left_group
FROM deletion_recipients AS d
JOIN message_deletions AS m ON m.message_id = d.message_id
LEFT JOIN participants AS p ON p.handle = d.recipient
LEFT JOIN binding_guard AS bg ON bg.handle = p.handle
LEFT JOIN messages AS live ON live.id = d.message_id
LEFT JOIN conversations AS c ON c.id = live.conversation_id
LEFT JOIN members AS a ON a.conversation_id = c.id AND a.handle = d.recipient
WHERE d.notice IN ('pending', 'uncertain') AND d.notice_detail IS NOT 'key_mismatch'
  AND (NOT :unsent OR d.notice = 'pending')
  AND (:message IS NULL OR d.message_id = :message)
ORDER BY m.rowid, d.recipient"""


def notice_text(message_id: str) -> str:
    return f"Callboard message {message_id} was deleted. Please check your local copies."


def _notice_obstacle(row: sqlite3.Row, oldest: str, away: Mapping[str, object]) -> str | None:
    if not row["reachable"] or row["route"] is None:
        return "no_local_agent"
    if row["holder_route"] is None:
        return "holder_unknown"
    if row["holder_route"] != row["route"]:
        return "handle_rebound"
    if row["gone"]:
        return "group_deleted"
    if row["left_group"]:
        return "not_a_member"
    if row["notice"] == "uncertain" and row["deleted_at"] < oldest:
        return "expired"
    if _is_exact_opencode(row) and (row["muted"] or row["recipient"] in away):
        return "hold_unsupported"
    return None


def _due_notices(
    conn: sqlite3.Connection, message_id: str | None, now: str, *, unsent: bool
) -> list[tuple[sqlite3.Row, Ring]]:
    scope = {"message": message_id, "unsent": unsent}
    if conn.execute(NOTICE_ROWS, scope).fetchone() is None:
        return []
    oldest = (datetime.fromisoformat(now) - NOTICE_WINDOW).strftime(STAMP)
    with write(conn):
        rows = conn.execute(NOTICE_ROWS, scope).fetchall()
        away = away_now(conn, now)
        judged = [(row, _notice_obstacle(row, oldest, away)) for row in rows]
        conn.executemany(
            "UPDATE deletion_recipients SET notice_detail = ?,"
            " notice = CASE notice WHEN 'pending' THEN 'skipped' ELSE notice END"
            " WHERE message_id = ? AND recipient = ?",
            [
                (obstacle, row["message_id"], row["recipient"])
                for row, obstacle in judged
                if obstacle is not None
            ],
        )
        conn.executemany(
            "UPDATE deletion_recipients SET notice = 'uncertain', notice_detail = 'outcome_unknown'"
            " WHERE message_id = ? AND recipient = ?",
            [(row["message_id"], row["recipient"]) for row, obstacle in judged if obstacle is None],
        )
    return [
        (
            row,
            Ring(
                f"delete:{row['message_id']}",
                row["recipient"],
                row["route"],
                "hold" if row["muted"] or row["recipient"] in away else "idle",
                NOTICE_SENDER,
                notice_text(row["message_id"]),
                exact_session=_is_exact_opencode(row),
                allow_wake=False,
            ),
        )
        for row, obstacle in judged
        if obstacle is None
    ]


def _notice_outcome(row: sqlite3.Row, rung: Rung) -> tuple[str, str | None]:
    if any(KEY_MISMATCH in warning for warning in rung.warnings):
        return "uncertain", "key_mismatch"
    if rung.failed:
        return "refused", "not_delivered"
    if rung.bellhop is not None:
        return "stored", None
    if rung.attempted:
        return "uncertain", "outcome_unknown"
    return row["notice"], row["notice_detail"]


def ring_notices(
    conn: sqlite3.Connection,
    caller: Caller,
    now: str,
    message_id: str | None = None,
    *,
    unsent: bool = False,
) -> tuple[int, list[str]]:
    due = _due_notices(conn, message_id, now, unsent=unsent)
    if not due:
        return 0, []
    cancel = threading.Event()
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(due))) as pool:
        try:
            rungs = list(pool.map(lambda item: ring_one(item[1], caller, cancel), due))
        except BaseException:
            cancel.set()
            raise
    outcomes = [
        (*_notice_outcome(row, rung), rung, row) for (row, _), rung in zip(due, rungs, strict=True)
    ]
    with write(conn):
        conn.executemany(
            "UPDATE deletion_recipients SET notice = ?, notice_detail = ?, notice_bellhop_id = ?"
            " WHERE message_id = ? AND recipient = ? AND notice IN ('pending', 'uncertain')",
            [
                (
                    state,
                    detail,
                    rung.bellhop.id if rung.bellhop and detail != "key_mismatch" else None,
                    row["message_id"],
                    row["recipient"],
                )
                for state, detail, rung, row in outcomes
            ],
        )
    stored = sum(state == "stored" for state, *_ in outcomes)
    return stored, [
        f"a deletion notice for {row['message_id']} is {state}"
        f"{f' ({detail})' if detail else ''};"
        f" callboard admin deletion {row['message_id']} lists it"
        for state, detail, _, row in outcomes
        if state != "stored"
    ]


def _cutoff(now: str) -> str:
    return (datetime.fromisoformat(now) - REFRESH_WINDOW).strftime(STAMP)


REFRESHABLE = {
    "recipient": "SELECT DISTINCT r.bellhop_id FROM receipts r"
    " JOIN messages m ON m.id = r.message_id WHERE r.recipient = ?",
    "message": "SELECT DISTINCT r.bellhop_id FROM receipts r"
    " JOIN messages m ON m.id = r.message_id WHERE r.message_id = ?",
}
REFRESHABLE_FILTER = (
    " AND r.bellhop_id IS NOT NULL AND r.ping != 'hold'"
    " AND r.ping_state IN ('pending', 'sending', 'sent')"
    " AND coalesce(r.bellhop_submitted_at, m.created_at) >= ?"
    " ORDER BY r.bellhop_id"
)


def _statuses(
    ids: Sequence[str], caller: Caller
) -> tuple[dict[str, BellhopMessage] | None, list[str]]:
    try:
        payload = call(caller, ["status", *ids, "--json"]).payload
        if payload.get("status") != "ok":
            return None, [f"refreshing receipts: bellhop status: {error_message(payload)}"]
        return parse_status(payload), [
            f"refreshing receipts: bellhop status: {item}"
            for item in dict.fromkeys(warnings_of(payload))
        ]
    except CallboardError as error:
        return None, [f"refreshing receipts: {error}"]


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
    updated = (found or {}).get(item.bellhop_id)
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
    warnings = _refresh_receipts(conn, scope, value, caller, now)
    ring_notices(conn, caller, now, unsent=True)
    return warnings


def _refresh_receipts(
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
        _store_states(conn, list(found.values()), now)
    return warnings


CONFIRM_BATCH = 50
CONFIRM_LIMIT = 200
UNSETTLED_COPIES = """SELECT bellhop_id FROM receipts WHERE message_id = ? AND inline = 1
AND bellhop_id IS NOT NULL AND ping_state IN ('pending', 'sending', 'sent') ORDER BY bellhop_id"""
UNSETTLED_DELETIONS = """SELECT bellhop_copy FROM deletion_recipients
WHERE evidence = 'uncertain' AND bellhop_copy IS NOT NULL
  AND (:message IS NULL OR message_id = :message)
ORDER BY checked_at IS NOT NULL, checked_at, rowid LIMIT :limit"""


def _record_confirmed(
    conn: sqlite3.Connection, batch: Sequence[str], found: Sequence[BellhopMessage], now: str
) -> None:
    confirmed = [
        {"id": item.id, "state": item.state, "now": now, "order": STATE_ORDER}
        for item in found
        if arrival(item) == "arrived"
    ]
    with write(conn):
        conn.executemany(
            "UPDATE deletion_recipients SET checked_at = ? WHERE bellhop_copy = ?",
            [(now, bellhop_id) for bellhop_id in batch],
        )
        conn.executemany(
            "UPDATE receipts SET ping_state = :state, read_at = coalesce(read_at, :now)"
            " WHERE bellhop_id = :id AND inline = 1"
            f" AND {NOT_BACKWARDS}",
            confirmed,
        )
        conn.executemany(
            "UPDATE deletion_recipients SET evidence = 'known', detail = 'inline_ring_late',"
            " notice = 'pending' WHERE bellhop_copy = :id AND evidence = 'uncertain'",
            confirmed,
        )


def _confirm(conn: sqlite3.Connection, ids: Sequence[str], caller: Caller, now: str) -> list[str]:
    collected: list[str] = []
    for start in range(0, len(ids), CONFIRM_BATCH):
        batch = ids[start : start + CONFIRM_BATCH]
        found, warnings = _statuses(batch, caller)
        collected.extend(warnings)
        if found is None:
            return list(dict.fromkeys(collected))
        _record_confirmed(conn, batch, list(found.values()), now)
    return list(dict.fromkeys(collected))


def confirm_before_deletion(
    conn: sqlite3.Connection, message_id: str, caller: Caller, now: str
) -> list[str]:
    ids = [row[0] for row in conn.execute(UNSETTLED_COPIES, (message_id,))]
    return _confirm(conn, ids, caller, now)


def confirm_deleted(
    conn: sqlite3.Connection, caller: Caller, now: str, message_id: str | None = None
) -> list[str]:
    rows = conn.execute(UNSETTLED_DELETIONS, {"message": message_id, "limit": CONFIRM_LIMIT})
    return _confirm(conn, [row[0] for row in rows], caller, now)
