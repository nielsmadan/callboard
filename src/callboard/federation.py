import sqlite3
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace

from callboard.config import Peer
from callboard.conversations import (
    attention_of,
    ensure_dm,
    require_participant,
    require_participants,
)
from callboard.errors import CallboardError
from callboard.federation_store import (
    DeliveryKey,
    EditRejection,
    MembershipRejection,
    MetadataRejection,
    Work,
    check_screening_refusal,
    claim_work,
    defer_work,
    edit_rejection,
    enqueue,
    find_origin,
    has_queued_work,
    membership_rejection,
    message_origin,
    metadata_rejection,
    next_work,
    queued_count,
    record_origin,
    record_remote_read,
    repair_missing_admission,
    reserve_intake,
    settle_work,
)
from callboard.federation_wire import Direct, Origin, ReadAck, accepted, fingerprint
from callboard.group_store import awaits_deleted, reaches_thread
from callboard.group_wire import (
    GROUP_EDIT,
    GROUP_EVENT,
    GROUP_MEMBERSHIP,
    GROUP_METADATA,
    GROUP_OPERATIONS,
    PARENT_DELIVERY_FAILED,
    group_accepted,
    without_parent,
)
from callboard.mentions import qualified_mentions
from callboard.messages import DeliveryOptions, check_parent, insert_delivery, message
from callboard.models import AuditOutcome, Message, Notification, Participant, RosterEntry
from callboard.receipts import attended
from callboard.refs import dm_id
from callboard.store import add_peer_participant, durable_write, participant, pin_machine
from callboard.threads import thread_audience, thread_root
from callboard.transport import ExchangeError, Request

MAX_WORK_PER_PEER = 16
type Send = Callable[[Peer, str, str, Mapping[str, object]], dict[str, object]]


def queue_direct(
    conn: sqlite3.Connection,
    machine: str,
    draft: Message,
    recipient: str,
    *,
    ping: Notification,
    flag: AuditOutcome | None = None,
) -> Message:
    try:
        draft.body.encode("utf-8")
    except UnicodeEncodeError as error:
        raise CallboardError("message body is not valid UTF-8 text", code="usage") from error
    peer = recipient.partition("/")[0]
    origin = Origin(machine, uuid.uuid4().hex)
    try:
        with durable_write(conn):
            pin_machine(conn, machine)
            require_participants(conn, [recipient])
            conversation_id = ensure_dm(conn, draft.sender, recipient, draft.created_at)
            check_parent(conn, draft.parent_id, conversation_id, caller=draft.sender)
            parent = None if draft.parent_id is None else message_origin(conn, draft.parent_id)
            if draft.parent_id is not None and parent is None:
                raise CallboardError("--reply-to: message has no federation origin", code="usage")
            request = Direct(
                origin,
                f"{machine}/{draft.sender}",
                recipient,
                require_participant(conn, draft.sender).kind,
                draft.body,
                parent,
                draft.created_at,
                ping,
            ).request()
            stored = insert_delivery(
                conn, replace(draft, conversation_id=conversation_id), (), {recipient: "none"}, flag
            )
            enqueue(conn, machine, peer, request, DeliveryKey(stored.id, recipient))
            record_origin(conn, origin, stored.id, fingerprint(request))
    except ExchangeError as error:
        raise CallboardError(
            "direct message exceeds the federation byte limit", code="usage"
        ) from error
    return stored


def _parent_id(conn: sqlite3.Connection, parent: Origin | None, conversation_id: str) -> str | None:
    if parent is None:
        return None
    found = find_origin(conn, parent)
    if found is None:
        raise ExchangeError("temporary", "reply parent has not arrived", code="missing_parent")
    local = message(conn, found.message_id)
    if local is None or local.conversation_id != conversation_id:
        raise ExchangeError(
            "rejected", "reply parent belongs to another chat", code="invalid_parent"
        )
    return found.message_id


def direct_destination(
    conn: sqlite3.Connection, direct: Direct
) -> tuple[Participant, str, str | None]:
    recipient = direct.recipient.partition("/")[2]
    target = participant(conn, recipient)
    if target is None:
        raise ExchangeError("rejected", "unknown local recipient", code="unknown_recipient")
    conversation_id = dm_id(direct.sender, recipient)
    return target, conversation_id, _parent_id(conn, direct.parent, conversation_id)


@dataclass(frozen=True)
class ReceiveOptions:
    now: str | None = None
    intake_space: bool = True
    flag: AuditOutcome | None = None
    intake_reserved: bool = False


DEFAULT_RECEIVE = ReceiveOptions()


def receive_direct(
    conn: sqlite3.Connection,
    direct: Direct,
    message_id: str,
    *,
    options: ReceiveOptions = DEFAULT_RECEIVE,
) -> None:
    peer = direct.origin.machine
    machine = direct.recipient.partition("/")[0]
    request = direct.request()
    digest = fingerprint(request)
    with durable_write(conn):
        pin_machine(conn, machine)
        check_screening_refusal(conn, digest)
        known = find_origin(conn, direct.origin)
        if known is not None:
            if known.fingerprint != digest:
                raise ExchangeError("rejected", "conflicting message identity", code="id_conflict")
            return
        target, conversation_id, parent = direct_destination(conn, direct)
        if not options.intake_reserved:
            reserve_intake(conn, request, peer, has_space=options.intake_space)
        sender = add_peer_participant(
            conn,
            peer,
            RosterEntry(direct.sender.partition("/")[2], direct.sender_kind),
            direct.created_at,
            directly_attested=True,
        )
        ensure_dm(conn, sender, target.handle, direct.created_at)
        root = thread_root(conn, parent)
        stored = Message(
            message_id,
            conversation_id,
            sender,
            direct.body,
            parent,
            direct.created_at,
            thread_id=root,
        )
        # Bare @handle in a paired DM addresses the recipient's machine, not the sender's.
        tagged = (
            (target.handle,)
            if qualified_mentions(direct.body, [direct.recipient], sender, machine)
            else ()
        )
        audience = thread_audience(
            conn, root, [target.handle], tagged=tagged, follow_by_default=True
        )
        wanted = attended(
            "dm",
            attention_of(conn, conversation_id, [target.handle])[target.handle],
            requested=direct.ping,
            mentioned=bool(tagged) or target.handle in audience.followers,
            silenced=direct.ping == "none",
        )
        ping = wanted if target.kind == "agent" else "none"
        pings = dict.fromkeys(audience.receivers, ping)
        insert_delivery(
            conn,
            stored,
            (),
            pings,
            options.flag,
            options=DeliveryOptions(inline_allowed=False, away_at=options.now),
        )
        record_origin(conn, direct.origin, stored.id, digest, relay_peer=peer)


def receive_read_ack(conn: sqlite3.Connection, peer: str, ack: ReadAck) -> None:
    with durable_write(conn):
        pin_machine(conn, ack.origin.machine)
        found = find_origin(conn, ack.origin)
        if found is None or not record_remote_read(conn, ack, peer, found.message_id):
            raise ExchangeError(
                "rejected", "receipt does not match a delivery", code="unknown_receipt"
            )


@dataclass(frozen=True)
class DrainResult:
    completed: int
    failed: int
    remaining: int
    error: ExchangeError | None
    receipts_next: bool
    membership_rejections: tuple[MembershipRejection, ...]
    edit_rejections: tuple[EditRejection, ...] = ()
    metadata_rejections: tuple[MetadataRejection, ...] = ()
    cooldown_operations: tuple[str, ...] = ()
    actionable_remaining: bool = False
    deferred_error: ExchangeError | None = None


@dataclass(frozen=True)
class DrainBudget:
    limit: int = MAX_WORK_PER_PEER
    can_start: Callable[[], bool] | None = None
    skip_operations: frozenset[str] = frozenset()


def _next_turn(
    conn: sqlite3.Connection,
    peer: str,
    attempted: list[int],
    receipts: bool,
    skip_operations: Collection[str] = (),
) -> tuple[Work | None, bool]:
    work = next_work(conn, peer, attempted, receipts=receipts, skip_operations=skip_operations)
    if work is not None:
        return work, not receipts
    return (
        next_work(conn, peer, attempted, receipts=not receipts, skip_operations=skip_operations),
        receipts,
    )


def _can_defer(error: ExchangeError, request: Request) -> bool:
    if error.kind == "temporary":
        if error.code == "screening_unavailable":
            return request.operation in (GROUP_EDIT, GROUP_METADATA)
        return error.code in (
            "missing_parent",
            "missing_group_state",
            "intake_capacity",
            "outbox_capacity",
            "group_limit",
        )
    if error.kind != "rejected":
        return False
    if error.code == "unsupported_operation":
        return request.operation in (GROUP_EDIT, GROUP_METADATA)
    return (
        error.code == "unknown_recipient"
        and request.operation == GROUP_MEMBERSHIP
        and request.payload.get("active") is True
    )


def _parent_failed(conn: sqlite3.Connection, work: Work) -> bool:
    if work.request.operation != GROUP_EVENT:
        return work.parent_state == "failed"
    return work.delivery is not None and awaits_deleted(
        conn, work.delivery.message_id, work.delivery.recipient
    )


def _outbound_request(conn: sqlite3.Connection, work: Work) -> tuple[Request, dict[str, object]]:
    unreachable = (
        work.request.operation == GROUP_EVENT
        and work.delivery is not None
        and not reaches_thread(conn, work.delivery.message_id, work.delivery.recipient)
    )
    stripped = work.parent_state == "failed" or unreachable
    request = without_parent(work.request) if stripped else work.request
    ack = group_accepted(request) if request.operation in GROUP_OPERATIONS else accepted(request)
    return request, ack


def _send_work(
    peer: Peer, machine: str, request: Request, ack: dict[str, object], send: Send
) -> ExchangeError | None:
    try:
        reply = send(peer, machine, request.operation, request.payload)
        if reply != ack:
            return ExchangeError("protocol", "invalid federation acknowledgement")
    except ExchangeError as error:
        return error
    return None


def _record_rejection(
    conn: sqlite3.Connection,
    work: Work,
    code: str,
    memberships: list[MembershipRejection],
    edits: list[EditRejection],
    metadatas: list[MetadataRejection],
) -> None:
    if (rejection := membership_rejection(conn, work, code)) is not None:
        memberships.append(rejection)
    if (edit := edit_rejection(conn, work, code)) is not None:
        edits.append(edit)
    if (metadata := metadata_rejection(conn, work, code)) is not None:
        metadatas.append(metadata)


def drain_peer(
    conn: sqlite3.Connection,
    machine: str,
    peer: Peer,
    send: Send,
    *,
    budget: DrainBudget = DrainBudget(),
    receipts_next: bool = False,
) -> DrainResult:
    completed = failed = 0
    attempted: list[int] = []
    skipped: set[str] = set(budget.skip_operations)
    cooldown_ops: list[str] = []
    rejections: list[MembershipRejection] = []
    edits: list[EditRejection] = []
    metadata_rejections: list[MetadataRejection] = []
    stopped = None
    deferred_error: ExchangeError | None = None
    for _ in range(budget.limit):
        if budget.can_start is not None and not budget.can_start():
            break
        work, receipts_next = _next_turn(conn, peer.name, attempted, receipts_next, skipped)
        if work is None:
            break
        attempted.append(work.seq)
        if _parent_failed(conn, work):
            failed += settle_work(conn, work, PARENT_DELIVERY_FAILED)
            continue
        if work.parent_state == "queued":
            defer_work(conn, work)
            continue
        request, ack = _outbound_request(conn, work)
        if not claim_work(conn, work):
            continue
        error = _send_work(peer, machine, request, ack, send)
        if error is None:
            completed += settle_work(conn, work)
        elif _can_defer(error, request):
            defer_work(conn, work)
            if error.code == "missing_group_state":
                repair_missing_admission(conn, work)
            elif error.code in ("unsupported_operation", "screening_unavailable"):
                skipped.add(request.operation)
                cooldown_ops.append(request.operation)
                if error.code == "screening_unavailable" and deferred_error is None:
                    deferred_error = error
        elif error.kind == "rejected":
            if settle_work(conn, work, error.code):
                failed += 1
                _record_rejection(conn, work, error.code, rejections, edits, metadata_rejections)
        else:
            stopped = error
            break
    remaining = queued_count(conn, peer.name)
    actionable_remaining = remaining > 0 and (
        not skipped or has_queued_work(conn, peer.name, skip_operations=skipped)
    )
    return DrainResult(
        completed,
        failed,
        remaining,
        stopped,
        receipts_next,
        tuple(rejections),
        tuple(edits),
        tuple(metadata_rejections),
        tuple(dict.fromkeys(cooldown_ops)),
        actionable_remaining,
        deferred_error,
    )
