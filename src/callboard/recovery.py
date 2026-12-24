import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import assert_never

from callboard.bellhop_client import (
    BellhopDeadlineExpired,
    BellhopTimeout,
    Caller,
    arrival,
    call,
    parse_status,
    warnings_of,
)
from callboard.config import Federation
from callboard.errors import CallboardError
from callboard.models import STAMP, BellhopMessage
from callboard.store import pinned_machine, schema_version

DEADLINE_SECONDS = 2.5
SCAN_CAP = 500
BATCH = 100
WINDOW = timedelta(hours=24)
REQUIRED_SCHEMA = 18
UNRECHECKED_WARNING = "cannot recheck transcripts"
UNKNOWN_DETAIL = "outcome unknown"

NO_OUTCOME = "no ring outcome recorded"
LOOKUP_FAILED = "bellhop status failed"
LOOKUP_TIMED_OUT = "bellhop status ran out of time"
NOT_RETURNED = "bellhop status did not return this ring"
STILL_SENDING = "bellhop is still sending the ring"
OUTCOME_UNKNOWN = "bellhop does not know the ring's outcome"
NOT_RECHECKED = "bellhop could not recheck the transcript"
UNCLEAR_READ = "bellhop does not say how the ring was read"
LOOKUP_REASONS = (LOOKUP_FAILED, LOOKUP_TIMED_OUT, NOT_RECHECKED)
STOPPED_EARLY = "stopped early at the scan cap or the deadline; next_cursor continues"
NOTHING_SETTLED = "the deadline passed before any receipt was settled; no next_cursor"

CURSOR = re.compile(
    r"r1\.([0-9]{1,18})\.([0-9]{1,18})\.([0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2}Z)"
)

UNREAD = """SELECT m.seq, m.id, r.recipient, m.sender, m.created_at,
  a.handle IS NOT NULL AS away, r.inline, r.ping_state, r.bellhop_id
FROM messages AS m
JOIN conversations AS c ON c.id = m.conversation_id
JOIN receipts AS r ON r.message_id = m.id
JOIN participants AS p ON p.handle = r.recipient
JOIN members AS mem ON mem.conversation_id = c.id AND mem.handle = r.recipient
LEFT JOIN message_origins AS o ON o.message_id = m.id
LEFT JOIN away AS a ON a.handle = r.recipient AND (a.ends_at IS NULL OR a.ends_at > :now)
WHERE (m.created_at, m.seq) > (:after_at, :after_seq) AND m.seq <= :through
  AND m.created_at >= :since
  AND c.kind = 'dm' AND c.archived = 0
  AND p.kind = 'agent' AND p.peer IS NULL AND p.pruned_at IS NULL AND p.route IS NOT NULL
  AND coalesce(mem.attention, 'all') != 'mute'
  AND r.ping IN ('idle', 'now') AND r.read_at IS NULL
  AND (r.inline = 0 OR coalesce(r.ping_state, '') NOT IN ('confirmed', 'read'))
  AND (o.relay_peer IS NULL OR o.relay_peer IN (SELECT value FROM json_each(:wakers)))
ORDER BY m.created_at, m.seq LIMIT :limit"""


@dataclass(frozen=True)
class Position:
    created_at: str
    seq: int


@dataclass(frozen=True)
class Cursor:
    through: int
    after: Position


@dataclass(frozen=True)
class Unread:
    position: Position
    id: str
    recipient: str
    sender: str
    away: bool
    inline: bool
    ping_state: str | None
    bellhop_id: str | None

    @property
    def lookup_id(self) -> str | None:
        return self.bellhop_id if self.inline else None


@dataclass(frozen=True)
class Candidate:
    id: str
    recipient: str
    sender: str
    created_at: str
    away: bool


@dataclass(frozen=True)
class Skipped:
    id: str
    recipient: str
    reason: str


@dataclass(frozen=True)
class Lookup:
    rings: Mapping[str, BellhopMessage] = field(default_factory=dict)
    failure: str | None = None
    rechecked: bool = True


@dataclass(frozen=True)
class Scan:
    candidates: tuple[Candidate, ...]
    skipped: tuple[Skipped, ...]
    position: Position


@dataclass(frozen=True)
class Listing:
    candidates: tuple[Candidate, ...] = ()
    skipped: tuple[Skipped, ...] = ()
    next_cursor: str | None = None
    incomplete: bool = False
    warnings: tuple[str, ...] = ()


def encode_cursor(cursor: Cursor) -> str:
    return f"r1.{cursor.through}.{cursor.after.seq}.{cursor.after.created_at}"


def decode_cursor(token: str) -> Cursor:
    found = CURSOR.fullmatch(token)
    if found is None:
        raise CallboardError("malformed cursor", code="usage")
    return Cursor(int(found[1]), Position(found[3], int(found[2])))


def unproven_ring(ring: BellhopMessage | None, *, rechecked: bool) -> str | None:
    if ring is None:
        return NOT_RETURNED
    match ring.state:
        case "pending" | "failed" | "confirmed":
            return None
        case "read":
            return UNCLEAR_READ if arrival(ring) == "unproven" else None
        case "sending":
            return STILL_SENDING
        case "sent":
            if (ring.detail or "").startswith(UNKNOWN_DETAIL):
                return OUTCOME_UNKNOWN
            return None if rechecked else NOT_RECHECKED
        case unhandled:
            assert_never(unhandled)


def judge(row: Unread, lookup: Lookup) -> Candidate | Skipped | None:
    candidate = Candidate(row.id, row.recipient, row.sender, row.position.created_at, row.away)
    if not row.inline:
        return candidate
    if row.bellhop_id is None:
        if row.ping_state == "failed":
            return candidate
        return Skipped(row.id, row.recipient, NO_OUTCOME)
    if lookup.failure is not None:
        return Skipped(row.id, row.recipient, lookup.failure)
    ring = lookup.rings.get(row.bellhop_id)
    if ring is not None and arrival(ring) == "arrived":
        return None
    reason = unproven_ring(ring, rechecked=lookup.rechecked)
    return candidate if reason is None else Skipped(row.id, row.recipient, reason)


def scan(
    fetch: Callable[[Position, int], Sequence[Unread]],
    look_up: Callable[[Sequence[str]], Lookup],
    expired: Callable[[], bool],
    start: Position,
    limit: int,
) -> Scan:
    candidates: list[Candidate] = []
    skipped: list[Skipped] = []
    position, examined = start, 0
    while len(candidates) < limit and examined < SCAN_CAP and not expired():
        rows = fetch(position, min(BATCH, SCAN_CAP - examined))
        if not rows:
            break
        ids = [row.lookup_id for row in rows if row.lookup_id is not None]
        found = look_up(ids) if ids else Lookup()
        # A page must advance, so a timeout is reported as skipped only when nothing else settled.
        retry_later = found.failure == LOOKUP_TIMED_OUT and examined > 0
        for row in rows:
            if retry_later and row.lookup_id is not None:
                return Scan(tuple(candidates), tuple(skipped), position)
            verdict = judge(row, found)
            if isinstance(verdict, Candidate):
                candidates.append(verdict)
            elif verdict is not None:
                skipped.append(verdict)
            position, examined = row.position, examined + 1
            if len(candidates) == limit:
                break
    return Scan(tuple(candidates), tuple(skipped), position)


def ring_lookup(caller: Caller, ids: Sequence[str]) -> Lookup:
    try:
        payload = call(caller, ["status", *ids, "--json"], worst=0).payload
        if payload.get("status") != "ok":
            return Lookup(failure=LOOKUP_FAILED)
        rings = parse_status(payload)
    except (BellhopTimeout, BellhopDeadlineExpired):
        return Lookup(failure=LOOKUP_TIMED_OUT)
    except CallboardError:
        return Lookup(failure=LOOKUP_FAILED)
    rechecked = not any(text.startswith(UNRECHECKED_WARNING) for text in warnings_of(payload))
    return Lookup(rings, rechecked=rechecked)


def _unread(
    conn: sqlite3.Connection, scope: Mapping[str, object], after: Position, limit: int
) -> list[Unread]:
    found = conn.execute(
        UNREAD, {**scope, "after_at": after.created_at, "after_seq": after.seq, "limit": limit}
    )
    return [
        Unread(
            Position(row["created_at"], row["seq"]),
            row["id"],
            row["recipient"],
            row["sender"],
            bool(row["away"]),
            bool(row["inline"]),
            row["ping_state"],
            row["bellhop_id"],
        )
        for row in found
    ]


def _wakers(conn: sqlite3.Connection, federation: Federation | None) -> list[str]:
    if federation is None or pinned_machine(conn) != federation.machine:
        return []
    return [peer.name for peer in federation.peers if peer.allow_wake]


def _warnings(skipped: Sequence[Skipped], stop: str | None) -> tuple[str, ...]:
    reasons = [
        f"some rings are unproven: {reason}"
        for reason in LOOKUP_REASONS
        if any(item.reason == reason for item in skipped)
    ]
    return (*reasons, stop) if stop else tuple(reasons)


def listing(
    conn: sqlite3.Connection,
    caller: Caller,
    federation: Federation | None,
    *,
    now: str,
    cursor: Cursor | None,
    limit: int,
) -> Listing:
    version = schema_version(conn)
    if version < REQUIRED_SCHEMA:
        raise CallboardError(
            f"store schema {version} is too old; recovery-candidates needs {REQUIRED_SCHEMA}"
            " and does not upgrade the store",
            code="store_unavailable",
        )
    if cursor is None:
        newest = conn.execute("SELECT coalesce(max(seq), 0) FROM messages").fetchone()[0]
        cursor = Cursor(int(newest), Position("", 0))
    scope = {
        "now": now,
        "since": (datetime.fromisoformat(now) - WINDOW).strftime(STAMP),
        "through": cursor.through,
        "wakers": json.dumps(_wakers(conn, federation)),
    }
    found = scan(
        lambda after, count: _unread(conn, scope, after, count),
        lambda ids: ring_lookup(caller, ids),
        lambda: time.monotonic() >= caller.deadline,
        cursor.after,
        limit,
    )
    more = bool(_unread(conn, scope, found.position, 1))
    advanced = found.position != cursor.after
    stop = None
    if more and not advanced:
        stop = NOTHING_SETTLED
    elif more and len(found.candidates) < limit:
        stop = STOPPED_EARLY
    return Listing(
        found.candidates,
        found.skipped,
        encode_cursor(Cursor(cursor.through, found.position)) if more and advanced else None,
        more or bool(found.skipped),
        _warnings(found.skipped, stop),
    )
