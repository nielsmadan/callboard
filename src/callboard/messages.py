# ruff: noqa: S608 — query fragments are fixed; all values are bound.
import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace

from callboard.attachments import insert_attachments
from callboard.config import AwayGroupRingRule
from callboard.conversations import (
    active_members,
    attention_of,
    canonical_id,
    conversation,
    conversation_of,
    ensure_dm,
    require_member,
    require_participants,
)
from callboard.errors import CallboardError
from callboard.group_store import (
    CALLER_CAN_READ_POST,
    GROUP_POST_JOINS,
    VISIBLE_THREAD,
    current_group,
)
from callboard.mentions import BROADCASTS, broadcast, mentioned, with_broadcast
from callboard.models import (
    MAX_SEQ,
    Attachment,
    AuditOutcome,
    ConfiguredAgent,
    Conversation,
    Delivered,
    Delivery,
    Message,
    MessageFilter,
    Ping,
    Ringing,
    RunningRoutes,
    SearchHit,
    SearchQuery,
    Sequenced,
    ThreadSummary,
    ThreadView,
    WaitingRing,
    attention_level,
)
from callboard.receipts import (
    attended,
    hold_away,
    insert_receipts,
    mark_read,
    ping_for,
    ring_level,
)
from callboard.store import (
    admit_dm_participant,
    away_of,
    durable_write,
    has_deletions,
    insert_audit,
    participant,
    read_transaction,
    running_agents,
    suppress_exact_opencode_holds,
    write,
)
from callboard.threads import followers, set_follow, thread_audience, thread_root


def _thread_of(row: sqlite3.Row, columns: Sequence[str]) -> str | None:
    name = "visible_thread" if "visible_thread" in columns else "thread_id"
    value: str | None = row[name] if name in columns else None
    return value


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
        thread_id=_thread_of(row, columns),
        deleted="deleted_at" in columns and row["deleted_at"] is not None,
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
  ) THEN m.parent_id END AS visible_parent,"""
    + VISIBLE_THREAD
    + """ AS visible_thread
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
    conn: sqlite3.Connection, conversation_id: str, caller: str, shown: str | None = None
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
    return require_member(conn, conversation_id, caller, shown), shared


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
) -> Message:
    stored = replace(draft, thread_id=draft.thread_id or thread_root(conn, draft.parent_id))
    conn.execute(
        "INSERT INTO messages"
        " (id, conversation_id, sender, body, parent_id, created_at, flagged, thread_id, sender_route)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            stored.id,
            stored.conversation_id,
            stored.sender,
            stored.body,
            stored.parent_id,
            stored.created_at,
            stored.flagged,
            stored.thread_id,
            stored.sender_route,
        ),
    )
    insert_attachments(conn, stored.id, attachments)
    return stored


NO_RUNNING_ROUTES = RunningRoutes()


@dataclass(frozen=True)
class DeliveryOptions:
    inline_allowed: bool = True
    exempt_away: frozenset[str] = frozenset()
    away_at: str | None = None


@dataclass(frozen=True)
class PostContext:
    flag: AuditOutcome | None = None
    running_routes: RunningRoutes = NO_RUNNING_ROUTES
    away_rules: tuple[AwayGroupRingRule, ...] = ()
    away_at: str | None = None


NO_CONTEXT = PostContext()
DEFAULT_DELIVERY = DeliveryOptions()


def insert_delivery(
    conn: sqlite3.Connection,
    draft: Message,
    attachments: Sequence[Attachment],
    pings: Mapping[str, Ping],
    flag: AuditOutcome | None,
    *,
    options: DeliveryOptions = DEFAULT_DELIVERY,
) -> Message:
    stored = insert_message(
        conn, replace(draft, flagged=True) if flag is not None else draft, attachments
    )
    away_time = stored.created_at if options.away_at is None else options.away_at
    held = suppress_exact_opencode_holds(
        conn,
        hold_away(pings, away_of(conn, list(pings), away_time), exempt=options.exempt_away),
    )
    insert_receipts(
        conn, stored, held, attached=bool(attachments), inline_allowed=options.inline_allowed
    )
    if flag is not None:
        conn.execute(
            "UPDATE conversations SET subject_flagged = 1"
            " WHERE id = ? AND kind = 'mail' AND subject_flagged = 0",
            (stored.conversation_id,),
        )
        insert_audit(conn, stored, held, flag)
    return stored


def send_direct(
    conn: sqlite3.Connection,
    draft: Message,
    recipient: str | ConfiguredAgent,
    attachments: Sequence[Attachment] = (),
    *,
    ringing: Ringing,
    flag: AuditOutcome | None = None,
) -> Delivered:
    handle = recipient.handle if isinstance(recipient, ConfiguredAgent) else recipient
    with write(conn):
        if isinstance(recipient, ConfiguredAgent):
            admit_dm_participant(conn, recipient, draft.created_at, reserved=handle in BROADCASTS)
        require_participants(conn, [handle])
        conversation_id = ensure_dm(conn, draft.sender, handle, draft.created_at)
        check_parent(conn, draft.parent_id, conversation_id, caller=draft.sender)
        tagged = mentioned(draft.body, [handle], draft.sender)
        root = thread_root(conn, draft.parent_id)
        audience = thread_audience(conn, root, [handle], tagged=tagged, follow_by_default=True)
        level = attended(
            "dm",
            attention_of(conn, conversation_id, [handle])[handle],
            requested=ring_level(now=ringing.now),
            mentioned=bool(tagged) or handle in audience.followers,
            silenced=ringing.silenced,
        )
        receivers = sorted(audience.receivers)
        stored = insert_delivery(
            conn,
            replace(draft, conversation_id=conversation_id, thread_id=root),
            attachments,
            {name: ping_for(level, route_of_handle(conn, name)) for name in receivers},
            flag,
        )
        away = away_of(conn, receivers, draft.created_at)
    return Delivered(stored, notify_away=tuple(away.values()))


def route_of_handle(conn: sqlite3.Connection, handle: str) -> str | None:
    found = participant(conn, handle)
    return found.route if found else None


def broadcast_mentions(
    conn: sqlite3.Connection,
    body: str,
    explicit: Sequence[str],
    members: Sequence[str],
    sender: str,
    running: RunningRoutes | None,
) -> tuple[str, ...]:
    reach = broadcast(body)
    here = running_agents(conn, members, running) if reach == "here" else frozenset()
    return with_broadcast(reach, explicit, members=members, sender=sender, here=here)


def _is_ordinary_local_group(conn: sqlite3.Connection, conversation_id: str) -> bool:
    group = current_group(conn, conversation_id)
    return group is None or (not group.shared and not group.retired)


def _is_active_local_human(conn: sqlite3.Connection, handle: str) -> bool:
    found = participant(conn, handle)
    return found is not None and found.kind == "human" and "/" not in found.handle


def _is_active_local_agent(conn: sqlite3.Connection, handle: str) -> bool:
    found = participant(conn, handle)
    return (
        found is not None
        and found.kind == "agent"
        and "/" not in found.handle
        and found.route is not None
    )


def _exempt_send_recipients(
    conn: sqlite3.Connection,
    found: Conversation,
    sender: str,
    candidates: Collection[str],
    away_rules: Sequence[AwayGroupRingRule],
) -> frozenset[str]:
    if (
        not away_rules
        or not candidates
        or found.kind != "group"
        or found.name is None
        or "/" in found.name
        or not _is_ordinary_local_group(conn, found.id)
        or not _is_active_local_human(conn, sender)
    ):
        return frozenset()
    configured = {
        rule.recipient for rule in away_rules if rule.sender == sender and rule.group == found.name
    }
    return frozenset(
        handle
        for handle in configured
        if handle in candidates and _is_active_local_agent(conn, handle)
    )


PENDING_AWAY_CANDIDATES = """SELECT r.message_id, r.recipient, m.sender, m.body,
  m.conversation_id, c.name AS group_name
FROM receipts AS r
JOIN messages AS m ON m.id = r.message_id
JOIN conversations AS c ON c.id = m.conversation_id
JOIN participants AS s ON s.handle = m.sender
JOIN participants AS p ON p.handle = r.recipient
JOIN members AS sm ON sm.conversation_id = c.id AND sm.handle = m.sender
JOIN members AS rm ON rm.conversation_id = c.id AND rm.handle = r.recipient
JOIN mentions AS mn ON mn.message_id = m.id AND mn.handle = r.recipient
LEFT JOIN message_origins AS o ON o.message_id = m.id
WHERE r.ping IN ('idle', 'now')
  AND r.ping_state = 'pending'
  AND r.bellhop_id IS NULL
  AND r.read_at IS NULL
  AND m.deleted_at IS NULL
  AND m.sender_route IS NULL
  AND o.message_id IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM group_posts AS gp JOIN group_instances AS gi ON gi.id = gp.instance_id
    WHERE gp.message_id = m.id AND (gi.shared OR gi.retired)
  )
  AND c.kind = 'group'
  AND c.name IS NOT NULL
  AND instr(c.name, '/') = 0
  AND s.kind = 'human' AND s.peer IS NULL AND s.pruned_at IS NULL
  AND p.kind = 'agent' AND p.peer IS NULL AND p.pruned_at IS NULL AND p.route IS NOT NULL
  AND coalesce(rm.attention, 'mentions') != 'mute'"""


def _mentions_by_message(
    conn: sqlite3.Connection, message_ids: Collection[str]
) -> dict[str, set[str]]:
    if not message_ids:
        return {}
    found: dict[str, set[str]] = {}
    rows = conn.execute(
        "SELECT message_id, handle FROM mentions"
        " WHERE message_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(message_ids)),),
    )
    for row in rows:
        found.setdefault(row["message_id"], set()).add(row["handle"])
    return found


def exempt_pending_rings(
    conn: sqlite3.Connection,
    message_ids: Sequence[str] | None,
    recipients: Sequence[str] | None,
    away_rules: Sequence[AwayGroupRingRule],
) -> frozenset[tuple[str, str]]:
    if not away_rules:
        return frozenset()
    rule_triples = {(rule.sender, rule.group, rule.recipient) for rule in away_rules}
    clauses = ""
    params: dict[str, object] = {}
    if message_ids is not None:
        clauses += " AND r.message_id IN (SELECT value FROM json_each(:ids))"
        params["ids"] = json.dumps(list(message_ids))
    if recipients is not None:
        clauses += " AND r.recipient IN (SELECT value FROM json_each(:recipients))"
        params["recipients"] = json.dumps(list(recipients))
    rows = [
        row
        for row in conn.execute(PENDING_AWAY_CANDIDATES + clauses, params).fetchall()
        if (row["sender"], row["group_name"], row["recipient"]) in rule_triples
    ]
    if not rows:
        return frozenset()
    mentions_map = _mentions_by_message(conn, {row["message_id"] for row in rows})
    exempt: set[tuple[str, str]] = set()
    members_cache: dict[str, set[str]] = {}
    local_group_cache: dict[str, bool] = {}
    for row in rows:
        conversation_id = row["conversation_id"]
        if conversation_id not in local_group_cache:
            local_group_cache[conversation_id] = _is_ordinary_local_group(conn, conversation_id)
        if not local_group_cache[conversation_id]:
            continue
        if conversation_id not in members_cache:
            members_cache[conversation_id] = set(active_members(conn, conversation_id))
        mention_pool = members_cache[conversation_id] | mentions_map.get(row["message_id"], set())
        if row["recipient"] in mentioned(row["body"], mention_pool, row["sender"]):
            exempt.add((row["message_id"], row["recipient"]))
    return frozenset(exempt)


def send_group(
    conn: sqlite3.Connection,
    draft: Message,
    attachments: Sequence[Attachment] = (),
    *,
    now: bool,
    context: PostContext = NO_CONTEXT,
) -> Delivered:
    found = require_member(conn, draft.conversation_id, draft.sender)
    check_parent(conn, draft.parent_id, draft.conversation_id, caller=draft.sender)
    handles = active_members(conn, draft.conversation_id)
    explicit = mentioned(draft.body, handles, draft.sender)
    tagged = broadcast_mentions(
        conn,
        draft.body,
        explicit,
        handles,
        draft.sender,
        context.running_routes,
    )
    root = thread_root(conn, draft.parent_id)
    members = [handle for handle in handles if handle != draft.sender]
    audience = thread_audience(conn, root, members, tagged=tagged, follow_by_default=False)
    recipients = [handle for handle in members if handle in audience.receivers]
    levels = attention_of(conn, draft.conversation_id, recipients)
    pings = {
        handle: ping_for(
            attended(
                found.kind,
                levels[handle],
                requested=ring_level(now=now) if handle in tagged else "idle",
                mentioned=handle in tagged or handle in audience.followers,
                silenced=False,
            ),
            route_of_handle(conn, handle),
        )
        for handle in recipients
    }
    candidates = [
        handle
        for handle in explicit
        if pings.get(handle) in {"idle", "now"}
        and attention_level("group", levels.get(handle)) != "mute"
    ]
    exempt = _exempt_send_recipients(conn, found, draft.sender, candidates, context.away_rules)
    away_time = draft.created_at if context.away_at is None else context.away_at
    stored = insert_delivery(
        conn,
        replace(draft, thread_id=root),
        attachments,
        pings,
        context.flag,
        options=DeliveryOptions(exempt_away=exempt, away_at=away_time),
    )
    insert_mentions(conn, stored.id, tagged)
    rung = audience.rung(tagged)
    away = away_of(conn, rung, away_time)
    return Delivered(stored, tagged, tuple(away.values()))


def insert_mentions(conn: sqlite3.Connection, message_id: str, handles: Sequence[str]) -> None:
    conn.executemany(
        "INSERT INTO mentions (message_id, handle) VALUES (?, ?)",
        [(message_id, handle) for handle in handles],
    )


def seq_of(conn: sqlite3.Connection, message_id: str) -> tuple[int, str] | None:
    row = conn.execute(
        "SELECT seq, conversation_id FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    return None if row is None else (row["seq"], row["conversation_id"])


_FILTERS = """
  AND m.seq > :after_seq AND m.seq < :before_seq
  AND (:since IS NULL OR m.created_at >= :since)
  AND (:before_day IS NULL OR m.created_at < :before_day)
  AND (:sender IS NULL OR m.sender = :sender)
  AND (:mentions IS NULL
    OR EXISTS (SELECT 1 FROM mentions n WHERE n.message_id = m.id AND n.handle = :mentions))
  AND (:replies_to IS NULL
    OR EXISTS (SELECT 1 FROM messages p WHERE p.id = m.parent_id AND p.sender = :replies_to))"""


def _ordered(query: str) -> Mapping[bool, str]:
    return {
        ascending: f"{query}{_FILTERS}\nORDER BY m.seq {'ASC' if ascending else 'DESC'}"
        "\nLIMIT :fetch"
        for ascending in (True, False)
    }


def _fetch(
    conn: sqlite3.Connection,
    statements: Mapping[bool, str],
    params: Mapping[str, object],
    filters: MessageFilter,
    limit: int,
) -> tuple[list[sqlite3.Row], bool]:
    rows = conn.execute(
        statements[filters.ascending],
        {
            **params,
            "since": filters.since,
            "before_day": filters.before_day,
            "before_seq": MAX_SEQ if filters.before_seq is None else filters.before_seq,
            "after_seq": 0 if filters.after_seq is None else filters.after_seq,
            "sender": filters.sender,
            "mentions": filters.mentions,
            "replies_to": filters.replies_to,
            "fetch": limit + 1,
        },
    ).fetchall()
    return rows[:limit], len(rows) > limit


_HISTORY = _ordered(
    _MESSAGE_VIEW
    + " LEFT JOIN group_posts AS a ON a.message_id = :anchor"
    + " WHERE m.conversation_id = :conversation AND "
    + CALLER_CAN_READ_POST
    + " AND (a.instance_id IS NULL OR g.instance_id = a.instance_id)"
    + " AND (:replies_to IS NOT NULL OR :sender IS NOT NULL OR :mentions IS NOT NULL OR "
    + VISIBLE_THREAD
    + " IS NULL)"
)


def history(
    conn: sqlite3.Connection,
    conversation_id: str,
    limit: int,
    caller: str,
    filters: MessageFilter,
    *,
    anchor: str | None = None,
) -> tuple[Conversation, list[Message], bool]:
    current = canonical_id(conn, conversation_id)
    found, _ = _history_access(conn, current, caller, conversation_id)
    rows, more = _fetch(
        conn,
        _HISTORY,
        {"conversation": current, "caller": caller, "anchor": anchor},
        filters,
        limit,
    )
    items = [message_of(row) for row in rows]
    return found, (items if filters.ascending else items[::-1]), more


_VISIBLE_STEP = (
    """
  LEFT JOIN group_posts AS g ON g.message_id = m.id
  LEFT JOIN group_instances AS i ON i.id = g.instance_id
  WHERE """
    + CALLER_CAN_READ_POST
)
_UP = (
    """WITH RECURSIVE up(id, parent_id) AS (
  SELECT id, parent_id FROM messages WHERE id = :id
  UNION ALL
  SELECT m.id, m.parent_id FROM messages AS m JOIN up ON m.id = up.parent_id"""
    + _VISIBLE_STEP
    + """
) SELECT u.id FROM up AS u
WHERE u.parent_id IS NULL OR NOT EXISTS (SELECT 1 FROM up AS p WHERE p.id = u.parent_id)"""
)
_THREAD = (
    """WITH RECURSIVE tree(id) AS (
  SELECT id FROM messages WHERE id = :root
  UNION
  SELECT m.id FROM messages AS m JOIN tree ON m.parent_id = tree.id"""
    + _VISIBLE_STEP
    + """ AND m.conversation_id = :conversation_id
)"""
    + _MESSAGE_VIEW
    + " WHERE (m.id IN (SELECT id FROM tree) OR m.thread_id = :root)"
    + " AND m.conversation_id = :conversation_id AND "
    + CALLER_CAN_READ_POST
    + " ORDER BY m.seq"
)
_SUMMARIES = (
    "SELECT m.thread_id AS root, count(*) AS count, max(m.seq) AS latest,"
    " m.sender AS latest_sender, m.created_at AS latest_at FROM messages AS m"
    + GROUP_POST_JOINS
    + " WHERE m.thread_id IN (SELECT value FROM json_each(:roots)) AND "
    + CALLER_CAN_READ_POST
    + " GROUP BY m.thread_id"
)


def _shown_root(conn: sqlite3.Connection, found: Message, caller: str) -> str:
    return found.thread_id or str(
        conn.execute(_UP, {"id": found.id, "caller": caller}).fetchone()["id"]
    )


_THREADED_KINDS = ("dm", "group")


def _sees_root(conn: sqlite3.Connection, found: Message, root: str) -> bool:
    return root == thread_root(conn, found.id)


def visible_thread_of(conn: sqlite3.Connection, message_id: str, caller: str) -> str | None:
    row = conn.execute(
        _MESSAGE_VIEW + " WHERE m.id = :id", {"id": message_id, "caller": caller}
    ).fetchone()
    return None if row is None else row["visible_thread"]


def follow_thread(conn: sqlite3.Connection, message_id: str, caller: str, *, follows: bool) -> None:
    with durable_write(conn):
        where, found = require_message(conn, message_id, caller)
        if where.kind not in _THREADED_KINDS:
            raise CallboardError("mail threads have no followers", code="usage")
        root = _shown_root(conn, found, caller)
        if not _sees_root(conn, found, root):
            raise CallboardError(
                "--follow and --unfollow apply to a thread whose first message you can read",
                code="usage",
            )
        set_follow(conn, root, caller, follows=follows)


def read_thread(
    conn: sqlite3.Connection,
    message_id: str,
    caller: str,
    now: str,
    *,
    peek: bool,
    holder_route: str | None = None,
) -> ThreadView:
    with read_transaction(conn) if peek else durable_write(conn):
        where, found = require_message(conn, message_id, caller)
        root = _shown_root(conn, found, caller)
        params = {"root": root, "conversation_id": where.id, "caller": caller}
        items = [message_of(row) for row in conn.execute(_THREAD, params)]
        waiting_rings = (
            []
            if peek
            else mark_read(
                conn, [item.id for item in items], caller, now, holder_route=holder_route
            )
        )
        following = (
            caller in followers(conn, root, [caller], follow_by_default=where.kind == "dm")
            if where.kind in _THREADED_KINDS and _sees_root(conn, found, root)
            else None
        )
    return ThreadView(where, root, items, following, waiting_rings)


def thread_summaries(
    conn: sqlite3.Connection, roots: Sequence[str], caller: str
) -> dict[str, ThreadSummary]:
    rows = conn.execute(_SUMMARIES, {"roots": json.dumps(list(roots)), "caller": caller})
    return {
        row["root"]: ThreadSummary(
            count=row["count"], latest_at=row["latest_at"], latest_sender=row["latest_sender"]
        )
        for row in rows
    }


def read_conversation(
    conn: sqlite3.Connection,
    conversation_id: str,
    caller: str,
    now: str,
    *,
    peek: bool,
    holder_route: str | None = None,
) -> tuple[Conversation, list[Message], list[WaitingRing]]:
    with read_transaction(conn) if peek else durable_write(conn):
        current = canonical_id(conn, conversation_id)
        found, shared = _history_access(conn, current, caller, conversation_id)
        view = _MESSAGE_VIEW if shared else "SELECT m.* FROM messages AS m"
        visible = " AND " + CALLER_CAN_READ_POST if shared else ""
        main = VISIBLE_THREAD + " IS NULL" if shared else "m.thread_id IS NULL"
        order = _GROUP_ORDER if shared else "m.seq DESC"
        rows = conn.execute(
            view
            + " JOIN receipts AS r ON r.message_id = m.id"
            + " WHERE m.conversation_id = :conversation AND r.recipient = :caller"
            " AND r.read_at IS NULL AND " + main + visible + " ORDER BY " + order,
            {"conversation": current, "caller": caller},
        )
        unread = [message_of(row) for row in reversed(rows.fetchall())]
        waiting_rings = (
            []
            if peek
            else mark_read(
                conn, [item.id for item in unread], caller, now, holder_route=holder_route
            )
        )
    return found, unread, waiting_rings


def read_message(
    conn: sqlite3.Connection,
    message_id: str,
    caller: str,
    now: str,
    *,
    peek: bool,
    holder_route: str | None = None,
) -> tuple[Conversation, Message, list[WaitingRing]]:
    with read_transaction(conn) if peek else durable_write(conn):
        where, found = require_message(conn, message_id, caller)
        waiting_rings = (
            [] if peek else mark_read(conn, [found.id], caller, now, holder_route=holder_route)
        )
    return where, found, waiting_rings


_SEARCH = (
    """SELECT c.*, m.seq AS message_seq, m.id AS message_id, m.sender AS message_sender,
  m.body AS message_body, m.created_at AS message_created_at, {deleted} AS message_deleted_at,
  CASE WHEN i.shared IS NOT 1 OR EXISTS (
    SELECT 1 FROM group_post_audience WHERE message_id = m.parent_id AND handle = :caller
  ) THEN m.parent_id END AS message_parent_id
FROM messages AS m
JOIN conversations AS c ON c.id = m.conversation_id"""
    + GROUP_POST_JOINS
    + "WHERE m.flagged = 0 AND "
    + CALLER_CAN_READ_POST
    + """  AND (:text IS NULL OR instr(callboard_casefold(m.body), :text) > 0
    OR (c.kind = 'mail' AND c.subject_flagged = 0 AND m.parent_id IS NULL
      AND instr(callboard_casefold(c.subject), :text) > 0))
  AND (NOT :has_attachment OR EXISTS (SELECT 1 FROM attachments a WHERE a.message_id = m.id))"""
)
# The unary + keeps SQLite on the seq range of the rowid, so ORDER BY seq needs no sort.
_MINE = """
  AND (+m.conversation_id IN (SELECT conversation_id FROM members WHERE handle = :caller)
    OR i.shared = 1)
  AND (:include_archived OR c.archived = 0)"""


def _search_sql(conn: sqlite3.Connection, *, scoped: bool) -> Mapping[bool, str]:
    deleted = "m.deleted_at" if has_deletions(conn) else "NULL"
    tail = "\n  AND m.conversation_id = :conversation_id" if scoped else _MINE
    return _ordered(_SEARCH.format(deleted=deleted) + tail)


def _hit(row: sqlite3.Row) -> SearchHit:
    found = Message(
        row["message_id"],
        row["id"],
        row["message_sender"],
        row["message_body"],
        row["message_parent_id"],
        row["message_created_at"],
        deleted=row["message_deleted_at"] is not None,
    )
    return SearchHit(Sequenced(row["message_seq"], found), conversation_of(row))


def search_messages(
    conn: sqlite3.Connection, caller: str, query: SearchQuery
) -> tuple[list[SearchHit], bool]:
    rows, more = _fetch(
        conn,
        _search_sql(conn, scoped=query.conversation_id is not None),
        {
            "caller": caller,
            "text": None if query.text is None else query.text.casefold(),
            "conversation_id": query.conversation_id,
            "has_attachment": query.has_attachment,
            "include_archived": query.include_archived,
        },
        query.filters,
        query.limit,
    )
    hits = [_hit(row) for row in rows]
    return (hits[::-1] if query.filters.ascending else hits), more
