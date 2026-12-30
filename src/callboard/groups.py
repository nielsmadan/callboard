import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, assert_never

from callboard.config import Federation, Peer
from callboard.conversations import (
    add_member,
    aliases_of,
    attention_of,
    canonical_id,
    clean_description,
    conversation,
    create_group,
    define_group,
    join_group,
    members,
    remove_member,
    repoint_group,
    require_free_name,
    require_group_member,
    require_member,
    require_participant,
    require_participants,
    require_rename_target,
    reserved_for,
    update_description,
    visible_group_name,
)
from callboard.errors import CallboardError
from callboard.federation_store import (
    DeliveryKey,
    cancel_group_deliveries,
    cancel_group_metadata,
    check_screening_refusal,
    enqueue,
    enqueue_metadata,
    enqueue_progress,
    enqueue_relay,
    find_origin,
    message_origin,
    record_group_read,
    record_late_copy,
    record_origin,
    report_group_delivery,
    reserve_intake,
)
from callboard.federation_wire import Origin, fingerprint
from callboard.group_store import (
    Admission,
    GroupInstance,
    accept_post,
    active_members,
    add_instance,
    admission,
    admit_post,
    admitted,
    apply_membership,
    audience_revision,
    bump_metadata_revision,
    current_group,
    drop_local_posts,
    group_by_id,
    import_legacy_posts,
    next_position,
    placement,
    position_used,
    prior_change,
    reaches_thread,
    record_change,
    remember_post,
    remember_revocation,
    retire,
    set_metadata_revision,
    share,
)
from callboard.group_wire import (
    MAX_POSITION,
    UNCONFIRMED_ERRORS,
    Change,
    EditAction,
    GroupChange,
    GroupEdit,
    GroupEvent,
    GroupExchange,
    GroupKey,
    GroupMembership,
    GroupMetadata,
    GroupPost,
    GroupRead,
    GroupReport,
    GroupSubmission,
    local_name,
    wire_name,
)
from callboard.mentions import qualified_mentions
from callboard.messages import (
    NO_CONTEXT,
    DeliveryOptions,
    PostContext,
    broadcast_mentions,
    check_parent,
    insert_delivery,
    insert_mentions,
    message,
    send_group,
)
from callboard.models import (
    Attachment,
    AuditOutcome,
    Conversation,
    Delivered,
    Delivery,
    Message,
    NewGroup,
    Notification,
    Participant,
    ParticipantKind,
    RosterEntry,
)
from callboard.receipts import attended, hold_away, insert_receipts, ring_level
from callboard.refs import NAME_LIMIT, split_qualified_name, validate_handle, validate_target
from callboard.store import (
    add_peer_participant,
    away_of,
    check_machine,
    durable_write,
    participant,
    pin_machine,
    suppress_exact_opencode_holds,
)
from callboard.threads import (
    adopt_parent_thread,
    detach_from_thread,
    thread_audience,
    thread_root,
)
from callboard.transport import ExchangeError, FailureKind, encode_request

MIXED_ATTACHMENTS = "federated groups do not support attachments"
MAX_GROUP_AUDIENCE = 64
MAX_SETTLEMENT_AUDIENCE = 256
RETRYABLE_LIMITS = frozenset({"outbox_capacity", "group_limit"})


def _check_group_size(size: int, limit: int) -> None:
    if size > limit:
        raise CallboardError(f"a shared group can have at most {limit} members", code="group_limit")


def _configuration(
    conn: sqlite3.Connection, federation: Federation | None, *, write: bool = True
) -> Federation:
    if federation is None:
        raise CallboardError(
            "configure federation before using a federated group", code="invalid_config"
        )
    if write:
        pin_machine(conn, federation.machine)
    else:
        check_machine(conn, federation.machine)
    return federation


def group_peer(federation: Federation | None, peer_name: str) -> Peer:
    if federation is not None:
        for peer in federation.peers:
            if peer.name == peer_name:
                return peer
    raise CallboardError(f"unknown federation peer '{peer_name}'", code="unknown_handle")


def _require_group_target(federation: Federation, handle: str) -> None:
    target = split_qualified_name(handle)
    if target is not None:
        group_peer(federation, target[0])


def _ensure_metadata_revision(
    conn: sqlite3.Connection, group: GroupInstance, stored: Conversation
) -> int:
    current = group_by_id(conn, group.key.id)
    revision = group.metadata_revision if current is None else current.metadata_revision
    if revision > 0:
        return revision
    if stored.description is not None or group.conversation_id != group.key.reference(
        group.key.home
    ):
        return bump_metadata_revision(conn, group)
    return 0


def _metadata_peers(conn: sqlite3.Connection, group: GroupInstance) -> list[str]:
    if not group.shared:
        return []
    handles = active_members(conn, group, limit=MAX_SETTLEMENT_AUDIENCE)
    return sorted({remote[0] for handle in handles if (remote := split_qualified_name(handle))})


def _enqueue_metadata_for_peers(
    conn: sqlite3.Connection,
    metadata: GroupMetadata,
    peers: Sequence[str],
    *,
    relay: bool = False,
) -> None:
    lane: Literal["normal", "relay"] = "relay" if relay else "normal"
    for peer in peers:
        enqueue_metadata(conn, metadata.group.home, peer, metadata, lane=lane)


def _fan_out_metadata(
    conn: sqlite3.Connection,
    group: GroupInstance,
    revision: int,
    name: str,
    description: str | None,
    *,
    relay: bool = False,
) -> None:
    peers = _metadata_peers(conn, group)
    if not peers:
        return
    metadata = GroupMetadata(group.key, revision, name, description)
    _enqueue_metadata_for_peers(conn, metadata, peers, relay=relay)


def _enqueue_peer_metadata(
    conn: sqlite3.Connection,
    group: GroupInstance,
    peers: Sequence[str],
    *,
    relay: bool = False,
) -> None:
    if not peers:
        return
    stored = conversation(conn, group.conversation_id)
    if stored is None:
        raise CallboardError("group metadata is unavailable", code="store_unavailable")
    metadata_revision = _ensure_metadata_revision(conn, group, stored)
    if metadata_revision == 0:
        return
    name = stored.name or group.conversation_id.removeprefix("group:")
    metadata = GroupMetadata(group.key, metadata_revision, name, stored.description)
    _enqueue_metadata_for_peers(conn, metadata, peers, relay=relay)


def _enqueue_member_metadata(
    conn: sqlite3.Connection,
    group: GroupInstance,
    handle: str,
    *,
    relay: bool = False,
) -> None:
    remote = split_qualified_name(handle)
    if remote is None:
        return
    _enqueue_peer_metadata(conn, group, (remote[0],), relay=relay)


def _remember_member(
    conn: sqlite3.Connection,
    group: GroupInstance,
    handle: str,
    now: str,
    *,
    active: bool,
    relay: bool = False,
) -> None:
    if active and group.shared:
        size = len(active_members(conn, group, limit=MAX_GROUP_AUDIENCE))
        _check_group_size(size + 1, MAX_GROUP_AUDIENCE)
    rev = next_position(conn, group)
    apply_membership(conn, group, handle, Admission(rev, active), now)
    remote = split_qualified_name(handle)
    if remote is None:
        return
    created = conversation(conn, group.conversation_id)
    if created is None:
        raise CallboardError("group metadata is unavailable", code="store_unavailable")
    event = GroupMembership(
        group.key,
        handle,
        rev,
        active,
        group.remote_open,
        wire_name(created.created_by, group.key.home),
        created.created_at,
    )
    if active:
        queue = enqueue_relay if relay else enqueue
        queue(conn, group.key.home, remote[0], event.request())
    else:
        enqueue_progress(conn, group.key.home, remote[0], event.request())


def _start_instance(conn: sqlite3.Connection, group: GroupInstance, now: str) -> None:
    add_instance(conn, group)
    for handle in members(conn, group.conversation_id):
        _remember_member(conn, group, handle, now, active=True)
    if group.shared:
        _enqueue_peer_metadata(conn, group, _metadata_peers(conn, group))
        import_legacy_posts(conn, group)


@dataclass(frozen=True)
class ScreeningTarget:
    conversation_id: str
    recipients: tuple[str, ...]


@dataclass(frozen=True)
class _PreparedGroup:
    alias: str
    targets: list[str]
    everyone: list[str]
    previous: GroupInstance | None
    reuse: bool
    shared: bool
    home: str | None


def _prepare_new_group(
    conn: sqlite3.Connection,
    wanted: NewGroup,
    caller: str,
    handles: Sequence[str],
    federation: Federation | None,
    *,
    write: bool,
) -> _PreparedGroup:
    alias = f"group:{wanted.name}"
    targets = [
        local_name(handle, federation.machine) if federation is not None else handle
        for handle in handles
    ]
    everyone = sorted({caller, *targets})
    previous = current_group(conn, alias)
    reuse = previous is not None and previous.retired
    shared = wanted.remote_open or any("/" in handle for handle in targets)
    home = None if previous is None else previous.key.home
    if shared:
        _check_group_size(len(everyone), MAX_GROUP_AUDIENCE)
        config = _configuration(conn, federation, write=write)
        home = config.machine
        for handle in targets:
            _require_group_target(config, handle)
    return _PreparedGroup(alias, targets, everyone, previous, reuse, shared, home)


def start_screening_target(
    conn: sqlite3.Connection,
    wanted: NewGroup,
    caller: str,
    handles: Sequence[str],
    federation: Federation | None,
) -> ScreeningTarget:
    prepared = _prepare_new_group(conn, wanted, caller, handles, federation, write=False)
    require_participants(conn, prepared.everyone)
    if not prepared.reuse:
        require_free_name(conn, wanted.name)
    return ScreeningTarget(prepared.alias, tuple(prepared.everyone))


def start_group(
    conn: sqlite3.Connection,
    wanted: NewGroup,
    caller: Participant,
    handles: Sequence[str],
    now: str,
    federation: Federation | None,
) -> tuple[Conversation, list[str]]:
    instance_id = uuid.uuid4().hex
    with durable_write(conn):
        prepared = _prepare_new_group(conn, wanted, caller.handle, handles, federation, write=True)
        created = create_group(
            conn, wanted, caller.handle, prepared.targets, now, reuse=prepared.reuse
        )
        if prepared.home is not None:
            version = 1 if prepared.previous is None else prepared.previous.key.version + 1
            key = GroupKey(prepared.home, wanted.name, instance_id, version)
            group = GroupInstance(
                key, prepared.alias, wanted.remote_open, retired=False, shared=prepared.shared
            )
            _start_instance(conn, group, now)
    return created, prepared.everyone


@dataclass(frozen=True)
class MembershipRequest:
    name: str
    caller: Participant
    action: Change
    target: str
    now: str
    join_key: GroupKey | None = None


@dataclass(frozen=True)
class MembershipResult:
    conversation_id: str
    changed: bool
    id: str | None = None
    retired: bool = False


@dataclass(frozen=True)
class RenameResult:
    conversation_id: str
    previous: str
    aliases: tuple[str, ...] = ()
    queued_id: str | None = None
    new_name: str | None = None

    def __post_init__(self) -> None:
        if (self.queued_id is None) != (self.new_name is None):
            raise ValueError("queued_id and new_name must either both be set or both be None")


@dataclass(frozen=True)
class DescribeResult:
    conversation_id: str
    description: str | None
    queued_id: str | None = None


def _membership_required(conn: sqlite3.Connection, group: GroupInstance, actor: str) -> Admission:
    status = admission(conn, group, actor)
    if status is None or not status.active:
        raise CallboardError(
            f"'{actor}' is not a member of {group.conversation_id}", code="not_a_member"
        )
    return status


def _edit_at_home(
    conn: sqlite3.Connection,
    group: GroupInstance,
    request: MembershipRequest,
    federation: Federation | None,
    *,
    relay: bool = False,
) -> MembershipResult:
    target = request.target
    name = group.conversation_id.removeprefix("group:")
    if request.action == "remove":
        _membership_required(conn, group, target)
        cancel_group_deliveries(conn, group.key, target)
        _remember_member(conn, group, target, request.now, active=False)
        remote = split_qualified_name(target)
        if remote is not None and remote[0] not in _metadata_peers(conn, group):
            cancel_group_metadata(conn, group.key, remote[0])
        empty = not active_members(conn, group, limit=1)
        if empty:
            retire(conn, group)
            if not group.shared:
                drop_local_posts(conn, group)
        return MembershipResult(group.conversation_id, True, retired=empty)
    if request.action == "join":
        if not join_group(conn, name, request.caller.handle, request.now):
            return MembershipResult(group.conversation_id, False)
    else:
        status = admission(conn, group, target)
        if status is not None and status.active:
            return MembershipResult(group.conversation_id, False)
        if "/" in target:
            _require_group_target(_configuration(conn, federation), target)
        if not add_member(conn, name, request.caller.handle, target, request.now):
            return MembershipResult(group.conversation_id, False)
    _remember_member(conn, group, target, request.now, active=True, relay=relay)
    _enqueue_member_metadata(conn, group, target, relay=relay)
    return MembershipResult(group.conversation_id, True)


def _queue_change(
    conn: sqlite3.Connection,
    request: MembershipRequest,
    federation: Federation,
    home: str,
    wire_id: str,
) -> MembershipResult:
    group_peer(federation, home)
    shown = f"group:{request.name}"
    revision = None
    if request.action == "join":
        joined = (
            group_by_id(conn, request.join_key.id)
            if request.join_key is not None
            else current_group(conn, canonical_id(conn, shown))
        )
        if joined is not None and not joined.retired:
            status = admission(conn, joined, request.caller.handle)
            if status is not None and status.active:
                return MembershipResult(joined.conversation_id, False)
        key = request.join_key
        if key is None:
            raise CallboardError("could not resolve the open group", code="federation_failed")
        conversation_id = shown
    else:
        alias = f"group:{visible_group_name(conn, request.name, request.caller.handle)}"
        group = current_group(conn, alias)
        require_member(conn, alias, request.caller.handle, shown)
        if group is None:
            raise CallboardError("group metadata is unavailable", code="store_unavailable")
        revision = _membership_required(conn, group, request.caller.handle).revision
        key = group.key
        conversation_id = alias
    event = GroupChange(
        key,
        Origin(federation.machine, wire_id),
        wire_name(request.caller.handle, federation.machine),
        request.caller.kind,
        request.action,
        wire_name(request.target, federation.machine),
        revision,
    )
    enqueue(conn, federation.machine, home, event.request())
    return MembershipResult(conversation_id, False, id=wire_id)


def change_group(
    conn: sqlite3.Connection, request: MembershipRequest, federation: Federation | None
) -> MembershipResult:
    target = local_name(request.target, federation.machine) if federation else request.target
    request = replace(request, target=target)
    remote = split_qualified_name(request.name)
    wire_id = uuid.uuid4().hex
    with durable_write(conn):
        if remote is not None:
            return _queue_change(
                conn, request, _configuration(conn, federation), remote[0], wire_id
            )
        shown = f"group:{request.name}"
        current_name = visible_group_name(conn, request.name, request.caller.handle)
        alias = f"group:{current_name}"
        request = replace(request, name=current_name)
        group = current_group(conn, alias)
        if group is not None and group.retired:
            raise CallboardError(f"no conversation {shown}", code="conversation_not_found")
        if request.action == "add" and "/" in target and (group is None or not group.shared):
            require_member(conn, alias, request.caller.handle, shown)
            config = _configuration(conn, federation)
            _require_group_target(config, target)
            require_participants(conn, [target])
            _check_group_size(len({*members(conn, alias), target}), MAX_GROUP_AUDIENCE)
            if group is None:
                key = GroupKey(config.machine, current_name, wire_id, 1)
                group = GroupInstance(key, alias, remote_open=False, retired=False)
                _start_instance(conn, group, request.now)
            else:
                share(conn, group)
                group = replace(group, shared=True)
        if group is None:
            return _edit_local(conn, request)
        if request.action != "join":
            _membership_required(conn, group, request.caller.handle)
        return _edit_at_home(conn, group, request, federation)


def _edit_local(conn: sqlite3.Connection, request: MembershipRequest) -> MembershipResult:
    caller, name = request.caller.handle, request.name
    conversation_id = f"group:{name}"
    if request.action == "join":
        return MembershipResult(conversation_id, join_group(conn, name, caller, request.now))
    if request.action == "add":
        return MembershipResult(
            conversation_id, add_member(conn, name, caller, request.target, request.now)
        )
    return MembershipResult(
        conversation_id, True, retired=remove_member(conn, name, caller, request.target)
    )


def rename_target_name(shown: str, raw_new_name: str) -> str:
    shown_name = shown.removeprefix("group:")
    source_remote = split_qualified_name(shown_name)
    if source_remote is None:
        return validate_handle(raw_new_name, "group")
    target_name = validate_target(raw_new_name, "group")
    target_remote = split_qualified_name(target_name)
    if target_remote is None:
        return target_name
    if target_remote[0] != source_remote[0]:
        raise CallboardError(
            f"cannot rename group:{shown_name} to another machine '{target_remote[0]}'",
            code="usage",
        )
    return target_remote[1]


@dataclass(frozen=True)
class _RemoteTarget:
    home: str
    config: Federation
    group: GroupInstance
    admission: Admission


@dataclass(frozen=True)
class _MetadataTarget:
    current: str
    caller: str
    stored: Conversation
    group: GroupInstance | None
    remote: _RemoteTarget | None = None


def _resolve_metadata_target(
    conn: sqlite3.Connection,
    shown: str,
    caller: str,
    federation: Federation | None,
    *,
    write: bool,
) -> _MetadataTarget:
    current = canonical_id(conn, shown)
    group = current_group(conn, current)
    if group is not None and group.retired:
        raise CallboardError(f"no conversation {shown}", code="conversation_not_found")
    stored = require_group_member(conn, current, caller, shown)
    remote = split_qualified_name(current.removeprefix("group:"))
    if remote is not None:
        config = _configuration(conn, federation, write=write)
        group_peer(config, remote[0])
        if group is None:
            raise CallboardError("group metadata is unavailable", code="store_unavailable")
        status = _membership_required(conn, group, caller)
        return _MetadataTarget(
            current, caller, stored, group, _RemoteTarget(remote[0], config, group, status)
        )
    if group is not None:
        _membership_required(conn, group, caller)
        if _metadata_peers(conn, group) or federation is not None:
            _configuration(conn, federation, write=write)
    return _MetadataTarget(current, caller, stored, group)


def _enqueue_remote_edit(
    conn: sqlite3.Connection,
    remote: _RemoteTarget,
    caller: str,
    wire_id: str,
    action: EditAction,
    value: str | None,
) -> None:
    origin = Origin(remote.config.machine, wire_id)
    actor = wire_name(caller, remote.config.machine)
    if action == "rename":
        if value is None:
            raise CallboardError("group rename requires a new name", code="usage")
        event = GroupEdit.rename(remote.group.key, origin, actor, value, remote.admission.revision)
    elif action == "describe":
        event = GroupEdit.describe(
            remote.group.key, origin, actor, value, remote.admission.revision
        )
    else:
        assert_never(action)
    enqueue(conn, remote.config.machine, remote.home, event.request())


def _apply_home_rename(
    conn: sqlite3.Connection,
    current: str,
    stored: Conversation,
    group: GroupInstance | None,
    new_name: str,
    *,
    relay: bool = False,
) -> str:
    new_id = f"group:{new_name}"
    if new_id == current:
        if group is not None and group.metadata_revision == 0:
            _enqueue_peer_metadata(conn, group, _metadata_peers(conn, group), relay=relay)
        return current
    require_rename_target(conn, current, new_name)
    repoint_group(conn, current, new_name)
    if group is not None:
        revision = bump_metadata_revision(conn, group)
        _fan_out_metadata(
            conn,
            replace(group, conversation_id=new_id),
            revision,
            new_name,
            stored.description,
            relay=relay,
        )
    return new_id


def _apply_home_description(
    conn: sqlite3.Connection,
    current: str,
    stored: Conversation,
    group: GroupInstance | None,
    description: str | None,
    *,
    relay: bool = False,
) -> None:
    if description == stored.description:
        if group is not None and group.metadata_revision == 0:
            _enqueue_peer_metadata(conn, group, _metadata_peers(conn, group), relay=relay)
        return
    update_description(conn, current, description)
    if group is not None:
        revision = bump_metadata_revision(conn, group)
        name = stored.name or current.removeprefix("group:")
        _fan_out_metadata(conn, group, revision, name, description, relay=relay)


def describe_screening_target(
    conn: sqlite3.Connection, shown: str, caller: str, federation: Federation | None
) -> ScreeningTarget:
    target = _resolve_metadata_target(conn, shown, caller, federation, write=False)
    return ScreeningTarget(target.current, tuple(members(conn, target.current)))


def rename_group(
    conn: sqlite3.Connection,
    shown: str,
    caller: str,
    new_name: str,
    federation: Federation | None = None,
) -> RenameResult:
    target_name = rename_target_name(shown, new_name)
    wire_id = uuid.uuid4().hex
    with durable_write(conn):
        target = _resolve_metadata_target(conn, shown, caller, federation, write=True)
        if target.remote is not None:
            _enqueue_remote_edit(conn, target.remote, target.caller, wire_id, "rename", target_name)
            return RenameResult(
                target.current,
                previous=target.current,
                queued_id=wire_id,
                new_name=f"{target.remote.home}/{target_name}",
            )
        new_id = _apply_home_rename(conn, target.current, target.stored, target.group, target_name)
        return RenameResult(
            new_id, previous=target.current, aliases=aliases_of(conn, [new_id])[new_id]
        )


def describe_group(
    conn: sqlite3.Connection,
    shown: str,
    caller: str,
    description: str | None,
    federation: Federation | None = None,
) -> DescribeResult:
    cleaned = clean_description(description)
    if cleaned is not None:
        try:
            cleaned.encode("utf-8")
        except UnicodeEncodeError as error:
            raise CallboardError("description is not valid UTF-8 text", code="usage") from error
    wire_id = uuid.uuid4().hex
    with durable_write(conn):
        target = _resolve_metadata_target(conn, shown, caller, federation, write=True)
        if target.remote is not None:
            _enqueue_remote_edit(conn, target.remote, target.caller, wire_id, "describe", cleaned)
            return DescribeResult(target.current, cleaned, queued_id=wire_id)
        _apply_home_description(conn, target.current, target.stored, target.group, cleaned)
        return DescribeResult(target.current, cleaned)


def _new_post(
    origin: Origin,
    draft: Message,
    kind: ParticipantKind,
    parent: Origin | None,
    *,
    ping: Notification,
) -> GroupPost:
    try:
        draft.body.encode("utf-8")
    except UnicodeEncodeError as error:
        raise CallboardError("message body is not valid UTF-8 text", code="usage") from error
    return GroupPost(
        origin,
        wire_name(draft.sender, origin.machine),
        kind,
        draft.body,
        parent,
        draft.created_at,
        ping,
    )


def _outbound_parent(
    conn: sqlite3.Connection, group: GroupInstance, draft: Message
) -> Origin | None:
    if draft.parent_id is None:
        return None
    check_parent(conn, draft.parent_id, draft.conversation_id, caller=draft.sender)
    previous = placement(conn, draft.parent_id)
    if previous is None or previous.instance != group.key.id:
        raise CallboardError("--reply-to: message belongs to another group", code="usage")
    return message_origin(conn, draft.parent_id)


def send_to_group(
    conn: sqlite3.Connection,
    draft: Message,
    files: Sequence[Attachment],
    federation: Federation | None,
    *,
    now: bool,
    context: PostContext = NO_CONTEXT,
) -> Delivered:
    wire_id = uuid.uuid4().hex
    flag = context.flag
    try:
        with durable_write(conn):
            shown = draft.conversation_id
            current_name = visible_group_name(conn, shown.removeprefix("group:"), draft.sender)
            draft = replace(draft, conversation_id=f"group:{current_name}")
            group = current_group(conn, draft.conversation_id)
            if group is None:
                return send_group(conn, draft, files, now=now, context=context)
            if group.retired:
                raise CallboardError(f"no conversation {shown}", code="conversation_not_found")
            if not group.shared:
                _outbound_parent(conn, group, draft)
                result = send_group(conn, draft, files, now=now, context=context)
                remember_post(conn, draft.id, group.key.id, next_position(conn, group))
                return result
            if files:
                raise CallboardError(MIXED_ATTACHMENTS, code="usage")
            config = _configuration(conn, federation)
            status = _membership_required(conn, group, draft.sender)
            parent = _outbound_parent(conn, group, draft)
            post = _new_post(
                Origin(config.machine, wire_id),
                draft,
                require_participant(conn, draft.sender).kind,
                parent,
                ping=ring_level(now=now),
            )
            if group.key.home == config.machine:
                return _publish(
                    conn, group, post, draft, post.fingerprint(group.key, with_parent=True), context
                )
            group_peer(config, group.key.home)
            return Delivered(_queue_post(conn, group, post, draft, status.revision, flag))
    except ExchangeError as error:
        raise CallboardError(
            "group message exceeds the federation byte limit", code="usage"
        ) from error


def _queue_post(
    conn: sqlite3.Connection,
    group: GroupInstance,
    post: GroupPost,
    draft: Message,
    revision: int,
    flag: AuditOutcome | None,
) -> Message:
    machine = post.origin.machine
    longest_name = "x" * NAME_LIMIT
    largest = GroupEvent(
        group.key, post, f"{longest_name}/{longest_name}", MAX_POSITION - 1, MAX_POSITION, False
    ).request()
    encode_request(group.key.home, largest.operation, largest.payload)
    stored = replace(draft, submission=Delivery("queued", None))
    stored = insert_delivery(conn, stored, (), {}, flag)
    remember_post(conn, stored.id, group.key.id, None)
    record_origin(conn, post.origin, stored.id, post.fingerprint(group.key, with_parent=False))
    admit_post(conn, stored.id, {stored.sender: revision})
    submission = GroupSubmission(group.key, post, revision)
    enqueue(conn, machine, group.key.home, submission.request(), submission=stored.id)
    return stored


def _home_ping(
    conn: sqlite3.Connection, handle: str, level: Notification, *, remote_author: bool
) -> Notification:
    if "/" in handle:
        return "none"
    target = participant(conn, handle)
    if target is None:
        return "none"
    if remote_author:
        return level if target.kind == "agent" else "none"
    return level if target.route is not None else "none"


def _post_audience(conn: sqlite3.Connection, group: GroupInstance) -> dict[str, int]:
    handles = active_members(conn, group, limit=MAX_GROUP_AUDIENCE + 1, deliverable=True)
    _check_group_size(len(handles), MAX_GROUP_AUDIENCE)
    return handles


def _publish(
    conn: sqlite3.Connection,
    group: GroupInstance,
    post: GroupPost,
    draft: Message,
    digest: str,
    context: PostContext,
) -> Delivered:
    machine = group.key.home
    handles = _post_audience(conn, group)
    order = next_position(conn, group)
    qualified = {wire_name(handle, machine) for handle in handles}
    explicit = [
        local_name(handle, machine)
        for handle in qualified_mentions(post.body, qualified, post.sender, post.origin.machine)
    ]
    remote_author = post.origin.machine != machine
    tagged = broadcast_mentions(
        conn,
        post.body,
        explicit,
        list(handles),
        draft.sender,
        None if remote_author else context.running_routes,
    )
    root = thread_root(conn, draft.parent_id)
    members = [handle for handle in handles if handle != draft.sender]
    local = [handle for handle in members if "/" not in handle]
    audience = thread_audience(conn, root, local, tagged=tagged, follow_by_default=False)
    recipients = [handle for handle in members if "/" in handle or handle in audience.receivers]
    levels = attention_of(conn, group.conversation_id, recipients)
    pings = {
        handle: _home_ping(
            conn,
            handle,
            attended(
                "group",
                levels[handle],
                requested=post.ping if handle in tagged else "idle",
                mentioned=handle in tagged or handle in audience.followers,
                silenced=post.ping == "none",
            ),
            remote_author=remote_author,
        )
        for handle in recipients
    }
    away_time = draft.created_at if context.away_at is None else context.away_at
    stored = insert_delivery(
        conn,
        replace(draft, group_position=order, thread_id=root),
        (),
        pings,
        context.flag,
        options=DeliveryOptions(inline_allowed=not remote_author, away_at=away_time),
    )
    remember_post(conn, stored.id, group.key.id, order)
    record_origin(
        conn,
        post.origin,
        stored.id,
        digest,
        relay_peer=post.origin.machine if remote_author else None,
    )
    admit_post(conn, stored.id, handles)
    insert_mentions(conn, stored.id, tagged)
    _fan_out(conn, group, post, stored, handles, tagged)
    away = away_of(conn, audience.rung(tagged), away_time)
    return Delivered(stored, tagged, tuple(away.values()))


def _can_reference(conn: sqlite3.Connection, message_id: str, recipient: str) -> bool:
    if not admitted(conn, message_id, recipient):
        return False
    status = conn.execute(
        "SELECT state FROM federation_deliveries WHERE message_id = ? AND recipient = ?",
        (message_id, recipient),
    ).fetchone()
    return status is None or status["state"] != "failed"


def _fan_out(
    conn: sqlite3.Connection,
    group: GroupInstance,
    post: GroupPost,
    stored: Message,
    handles: dict[str, int],
    tagged: tuple[str, ...],
) -> None:
    order = stored.group_position
    if order is None:
        raise CallboardError("group order is unavailable", code="store_unavailable")
    relayed = post.origin.machine != group.key.home
    queue = enqueue_relay if relayed else enqueue
    for handle, revision in handles.items():
        remote = split_qualified_name(handle)
        if remote is not None:
            visible_parent = stored.parent_id is not None and reaches_thread(
                conn, stored.id, handle
            )
            copy = post if visible_parent else replace(post, parent=None)
            event = GroupEvent(group.key, copy, handle, revision, order, handle in tagged)
            delivery = None if stored.sender == handle else DeliveryKey(stored.id, handle)
            queue(conn, group.key.home, remote[0], event.request(), delivery)
        if relayed and stored.sender != handle:
            report_group_delivery(conn, DeliveryKey(stored.id, handle), initial=True)


@dataclass(frozen=True)
class GroupReceiver:
    federation: Federation
    peer: str
    local_id: str
    now: str
    intake_space: bool = True
    flag: AuditOutcome | None = None
    intake_reserved: bool = False
    description_refused: bool = False

    @property
    def machine(self) -> str:
        return self.federation.machine


def _rejected(code: str) -> ExchangeError:
    return ExchangeError("rejected", "group exchange refused", code=code)


def _known_group(conn: sqlite3.Connection, key: GroupKey) -> GroupInstance | None:
    instance = group_by_id(conn, key.id)
    if instance is None:
        return None
    if instance.key != key:
        raise _rejected("group_conflict")
    return instance


def _home_group(conn: sqlite3.Connection, key: GroupKey) -> GroupInstance:
    current = group_by_id(conn, key.id)
    if current is None or current.retired or current.key != key:
        raise _rejected("group_gone")
    return current


def _assert_active(
    conn: sqlite3.Connection, group: GroupInstance, actor: str, revision: int | None
) -> None:
    status = admission(conn, group, actor)
    if status is None or not status.active or status.revision != revision:
        raise _rejected("not_a_member")


def _remote_change(conn: sqlite3.Connection, event: GroupChange, receiver: GroupReceiver) -> None:
    digest = fingerprint(event.request())
    prior = prior_change(conn, event.origin)
    if prior is not None:
        if digest != prior:
            raise _rejected("id_conflict")
        return
    group = _home_group(conn, event.group)
    target = local_name(event.target, receiver.machine)
    reserve_intake(conn, event.request(), receiver.peer, has_space=receiver.intake_space)
    if event.action == "join":
        if not group.remote_open:
            raise _rejected("group_closed")
        add_peer_participant(
            conn,
            receiver.peer,
            RosterEntry(event.actor.partition("/")[2], event.kind),
            receiver.now,
            directly_attested=True,
        )
        status = admission(conn, group, event.actor)
        if status is None or not status.active:
            _remember_member(conn, group, target, receiver.now, active=True, relay=True)
            _enqueue_member_metadata(conn, group, target, relay=True)
    else:
        _assert_active(conn, group, event.actor, event.admission)
        actor = participant(conn, event.actor)
        if actor is None:
            raise _rejected("unknown_handle")
        request = MembershipRequest(
            group.conversation_id.removeprefix("group:"), actor, event.action, target, receiver.now
        )
        try:
            _edit_at_home(conn, group, request, receiver.federation, relay=True)
        except CallboardError as error:
            if error.code in RETRYABLE_LIMITS:
                raise
            raise _rejected(error.code) from error
    record_change(conn, event.origin, digest)


def _edit_destination(
    conn: sqlite3.Connection, event: GroupEdit
) -> tuple[GroupInstance, Conversation]:
    group = _home_group(conn, event.group)
    _assert_active(conn, group, event.actor, event.admission)
    stored = conversation(conn, group.conversation_id)
    if stored is None:
        raise _rejected("group_gone")
    return group, stored


def edit_screening_destination(
    conn: sqlite3.Connection, event: GroupEdit
) -> ScreeningTarget | None:
    if event.action != "describe" or event.description is None:
        return None
    group, _ = _edit_destination(conn, event)
    cleaned = clean_description(event.description)
    if cleaned is None:
        return None
    handles = active_members(conn, group, limit=MAX_SETTLEMENT_AUDIENCE)
    recipients = tuple(handle for handle in handles if handle != event.actor)
    return ScreeningTarget(group.conversation_id, recipients)


def _remote_edit(conn: sqlite3.Connection, event: GroupEdit, receiver: GroupReceiver) -> None:
    request = event.request()
    digest = fingerprint(request)
    if event.action == "describe" and event.description is not None:
        check_screening_refusal(conn, digest)
    prior = prior_change(conn, event.origin)
    if prior is not None:
        if digest != prior:
            raise _rejected("id_conflict")
        return
    group, stored = _edit_destination(conn, event)
    if not receiver.intake_reserved:
        reserve_intake(conn, request, receiver.peer, has_space=receiver.intake_space)
    if event.action == "rename":
        if event.name is None:
            raise _rejected("invalid_request")
        try:
            _apply_home_rename(conn, group.conversation_id, stored, group, event.name, relay=True)
        except CallboardError as error:
            if error.code in RETRYABLE_LIMITS:
                raise
            raise _rejected(error.code) from error
    elif event.action == "describe":
        _apply_home_description(
            conn,
            group.conversation_id,
            stored,
            group,
            clean_description(event.description),
            relay=True,
        )
    else:
        raise _rejected("unsupported_operation")
    record_change(conn, event.origin, digest)


@dataclass(frozen=True)
class _MetadataDestination:
    group: GroupInstance
    current: str
    new_name: str
    new_id: str


def _metadata_destination(
    conn: sqlite3.Connection, event: GroupMetadata, machine: str
) -> _MetadataDestination | None:
    group = _event_group(conn, event.group, machine)
    if group.retired or event.revision <= group.metadata_revision:
        return None
    current = group.conversation_id
    new_name = f"{event.group.home}/{event.name}"
    new_id = f"group:{new_name}"
    if new_id != current and (
        conversation(conn, new_id) is not None or reserved_for(conn, new_id) not in (None, current)
    ):
        raise _rejected("group_conflict")
    return _MetadataDestination(group, current, new_name, new_id)


def metadata_screening_destination(
    conn: sqlite3.Connection, event: GroupMetadata, machine: str
) -> ScreeningTarget | None:
    if event.description is None:
        return None
    destination = _metadata_destination(conn, event, machine)
    if destination is None:
        return None
    stored = conversation(conn, destination.current)
    cleaned = clean_description(event.description)
    if cleaned is None or (stored is not None and stored.description == cleaned):
        return None
    recipients = tuple(active_members(conn, destination.group, limit=MAX_SETTLEMENT_AUDIENCE))
    return ScreeningTarget(destination.new_id, recipients)


def _receive_metadata(
    conn: sqlite3.Connection, event: GroupMetadata, receiver: GroupReceiver
) -> None:
    destination = _metadata_destination(conn, event, receiver.machine)
    if destination is None:
        return
    if not receiver.intake_reserved:
        reserve_intake(conn, event.request(), receiver.peer, has_space=receiver.intake_space)
    if destination.new_id != destination.current:
        repoint_group(conn, destination.current, destination.new_name)
    if not receiver.description_refused:
        update_description(conn, destination.new_id, clean_description(event.description))
    set_metadata_revision(conn, destination.group, event.revision)


def _replica(
    conn: sqlite3.Connection, event: GroupMembership, receiver: GroupReceiver
) -> GroupInstance | None:
    key = event.group
    known = _known_group(conn, key)
    if known is not None:
        latest = current_group(conn, known.conversation_id)
        if latest is not None and key.version < latest.key.version:
            return None
        if known.remote_open != event.remote_open:
            raise _rejected("group_conflict")
        stored = conversation(conn, known.conversation_id)
        if (
            stored is None
            or stored.created_by != event.creator
            or stored.created_at != event.created_at
        ):
            raise _rejected("group_conflict")
        return known
    alias = key.reference(receiver.machine)
    resolved = canonical_id(conn, alias)
    current = current_group(conn, resolved)
    if current is not None:
        if key.version < current.key.version:
            return None
        if key.version == current.key.version:
            raise _rejected("group_conflict")
        retire(conn, current)
        if resolved != alias:
            repoint_group(conn, resolved, alias.removeprefix("group:"))
    creator = add_peer_participant(
        conn,
        receiver.peer,
        RosterEntry(event.creator.partition("/")[2], "human"),
        event.created_at,
        directly_attested=True,
    )
    definition = NewGroup(alias.removeprefix("group:"), None, False)
    define_group(conn, definition, creator, event.created_at, reuse=current is not None)
    instance = GroupInstance(key, alias, event.remote_open, retired=False)
    add_instance(conn, instance)
    return instance


def _receive_membership(
    conn: sqlite3.Connection, event: GroupMembership, receiver: GroupReceiver
) -> None:
    group = _replica(conn, event, receiver)
    if group is None:
        return
    handle = local_name(event.recipient, receiver.machine)
    previous = admission(conn, group, handle)
    if previous is not None and event.revision <= previous.revision:
        if event.revision == previous.revision and event.active != previous.active:
            raise _rejected("membership_conflict")
        return
    present = participant(conn, handle, include_pruned=not event.active) is not None
    if event.active:
        if not present:
            raise ExchangeError(
                "temporary", "group recipient has not joined locally", code="missing_group_state"
            )
        if previous is None or not previous.active:
            size = len(active_members(conn, group, limit=MAX_SETTLEMENT_AUDIENCE))
            _check_group_size(size + 1, MAX_SETTLEMENT_AUDIENCE)
    if event.active or previous is None:
        reserve_intake(conn, event.request(), receiver.peer, has_space=receiver.intake_space)
    if present:
        apply_membership(conn, group, handle, Admission(event.revision, event.active), receiver.now)
    else:
        remember_revocation(conn, group, handle, event.revision)


def _accepted_parent(
    conn: sqlite3.Connection,
    group: GroupInstance,
    origin: Origin | None,
    *,
    missing: FailureKind,
    before: int | None = None,
) -> str | None:
    if origin is None:
        return None
    found = find_origin(conn, origin)
    previous = None if found is None else placement(conn, found.message_id)
    if found is None or (previous is not None and previous.position is None):
        code = "missing_parent" if missing == "temporary" else "invalid_parent"
        raise ExchangeError(missing, "group reply parent is unavailable", code=code)
    if (
        previous is None
        or previous.instance != group.key.id
        or (before is not None and previous.position is not None and previous.position >= before)
    ):
        raise _rejected("invalid_parent")
    return found.message_id


def _submission_destination(
    conn: sqlite3.Connection, event: GroupSubmission
) -> tuple[GroupInstance, str | None]:
    post = event.post
    group = _home_group(conn, event.group)
    _assert_active(conn, group, post.sender, event.admission)
    parent = _accepted_parent(conn, group, post.parent, missing="rejected")
    if parent is not None and not _can_reference(conn, parent, post.sender):
        raise _rejected("invalid_parent")
    return group, parent


def _receive_post(
    conn: sqlite3.Connection, event: GroupSubmission, receiver: GroupReceiver
) -> None:
    request = event.request()
    digest = fingerprint(request)
    check_screening_refusal(conn, digest)
    post = event.post
    prior = find_origin(conn, post.origin)
    if prior is not None:
        if prior.fingerprint != digest:
            raise _rejected("id_conflict")
        return
    group, parent = _submission_destination(conn, event)
    if not receiver.intake_reserved:
        reserve_intake(conn, request, receiver.peer, has_space=receiver.intake_space)
    add_peer_participant(
        conn,
        receiver.peer,
        RosterEntry(post.sender.partition("/")[2], post.kind),
        receiver.now,
        directly_attested=True,
    )
    draft = Message(
        receiver.local_id, group.conversation_id, post.sender, post.body, parent, post.created_at
    )
    try:
        _publish(conn, group, post, draft, digest, PostContext(receiver.flag, away_at=receiver.now))
    except ExchangeError as error:
        raise _rejected("message_limit") from error


def _check_replica_admission(
    conn: sqlite3.Connection,
    group: GroupInstance,
    event: GroupEvent,
    recipient: str,
) -> None:
    status = admission(conn, group, recipient)
    if group.retired or (status is not None and status.revision > event.admission):
        raise _rejected("membership_ended")
    if status is None or status.revision < event.admission:
        raise ExchangeError(
            "temporary", "group admission has not arrived", code="missing_group_state"
        )
    if not status.active:
        raise _rejected("membership_ended")


def _event_group(conn: sqlite3.Connection, key: GroupKey, machine: str) -> GroupInstance:
    group = _known_group(conn, key)
    if group is not None:
        return group
    current = current_group(conn, canonical_id(conn, key.reference(machine)))
    if current is not None and current.key.version >= key.version:
        raise _rejected("membership_ended")
    raise ExchangeError("temporary", "group admission has not arrived", code="missing_group_state")


def _new_replica_parent(
    conn: sqlite3.Connection, event: GroupEvent, group: GroupInstance, machine: str, recipient: str
) -> str | None:
    if event.recipient == event.post.sender:
        raise _rejected("unknown_submission")
    _check_replica_admission(conn, group, event, recipient)
    parent = _accepted_parent(
        conn, group, event.post.parent, missing="temporary", before=event.position
    )
    if event.post.origin.machine == machine:
        raise _rejected("unknown_submission")
    if position_used(conn, group.key.id, event.position):
        raise _rejected("position_conflict")
    if participant(conn, recipient) is None:
        raise _rejected("unknown_recipient")
    return parent


def group_screening_destination(
    conn: sqlite3.Connection, event: GroupSubmission | GroupEvent, machine: str
) -> tuple[str, tuple[str, ...]]:
    if isinstance(event, GroupSubmission):
        group, _ = _submission_destination(conn, event)
        try:
            audience = _post_audience(conn, group)
        except CallboardError as error:
            raise ExchangeError("temporary", str(error), code=error.code) from error
        return group.conversation_id, tuple(
            handle for handle in audience if handle != event.post.sender
        )
    group = _event_group(conn, event.group, machine)
    recipient = local_name(event.recipient, machine)
    _new_replica_parent(conn, event, group, machine, recipient)
    return group.conversation_id, (recipient,)


def _receive_event(conn: sqlite3.Connection, event: GroupEvent, receiver: GroupReceiver) -> None:
    request = event.request()
    check_screening_refusal(conn, fingerprint(request))
    group = _event_group(conn, event.group, receiver.machine)
    post = event.post
    recipient = local_name(event.recipient, receiver.machine)
    own_echo = event.recipient == post.sender
    known = find_origin(conn, post.origin)
    digest = post.fingerprint(group.key, with_parent=False)
    if known is not None and known.fingerprint != digest:
        raise _rejected("id_conflict")
    previous = None if known is None else audience_revision(conn, known.message_id, recipient)
    if previous is not None and previous != event.admission:
        raise _rejected("membership_conflict")
    if known is None:
        parent = _new_replica_parent(conn, event, group, receiver.machine, recipient)
    else:
        if previous is None:
            if own_echo:
                raise _rejected("unknown_submission")
            _check_replica_admission(conn, group, event, recipient)
        parent = _accepted_parent(
            conn, group, post.parent, missing="temporary", before=event.position
        )
    if previous is None:
        if known is not None:
            full = conn.execute(
                """SELECT 1 FROM group_audience WHERE message_id = ? LIMIT 1 OFFSET ?""",
                (known.message_id, MAX_SETTLEMENT_AUDIENCE - 1),
            ).fetchone()
            if full is not None:
                raise _rejected("audience_limit")
        if not receiver.intake_reserved:
            reserve_intake(conn, request, receiver.peer, has_space=receiver.intake_space)
    if known is not None:
        message_id = known.message_id
        existing = placement(conn, message_id)
        stored = message(conn, message_id)
        if (
            existing is None
            or stored is None
            or existing.position not in (None, event.position)
            or (stored.parent_id is not None and parent is not None and stored.parent_id != parent)
        ):
            raise _rejected("id_conflict")
        if existing.position is None and position_used(conn, group.key.id, event.position):
            raise _rejected("position_conflict")
        _accept_copy(conn, stored, event.position, parent, own=stored.sender == recipient)
        if previous is not None:
            return
    else:
        message_id = _insert_replica(conn, event, group, receiver, parent)
    admit_post(conn, message_id, {recipient: event.admission})
    _replica_receipt(conn, message_id, event, recipient, now=receiver.now)


def _accept_copy(
    conn: sqlite3.Connection, stored: Message, position: int, parent: str | None, *, own: bool
) -> None:
    accept_post(conn, stored.id, position, parent)
    if parent is None and own:
        detach_from_thread(conn, stored.id)
    adopt_parent_thread(conn, stored.id, parent)


def _insert_replica(
    conn: sqlite3.Connection,
    event: GroupEvent,
    group: GroupInstance,
    receiver: GroupReceiver,
    parent: str | None,
) -> str:
    post = event.post
    sender = post.sender
    add_peer_participant(
        conn,
        post.origin.machine,
        RosterEntry(sender.partition("/")[2], post.kind),
        post.created_at,
        directly_attested=post.origin.machine == receiver.peer,
    )
    stored = Message(
        receiver.local_id,
        group.conversation_id,
        sender,
        post.body,
        parent,
        post.created_at,
    )
    insert_delivery(conn, stored, (), {}, receiver.flag)
    remember_post(conn, stored.id, group.key.id, event.position)
    record_origin(
        conn,
        post.origin,
        stored.id,
        post.fingerprint(group.key, with_parent=False),
        relay_peer=receiver.peer,
    )
    return stored.id


def _replica_receipt(
    conn: sqlite3.Connection,
    message_id: str,
    event: GroupEvent,
    recipient: str,
    *,
    now: str,
) -> None:
    stored = message(conn, message_id)
    target = participant(conn, recipient)
    if stored is None or target is None:
        raise _rejected("unknown_recipient")
    if event.mentioned:
        insert_mentions(conn, stored.id, [recipient])
    tagged = [recipient] if event.mentioned else []
    audience = thread_audience(
        conn, stored.thread_id, [recipient], tagged=tagged, follow_by_default=False
    )
    level = attention_of(conn, stored.conversation_id, [recipient])[recipient]
    wanted = attended(
        "group",
        level,
        requested=event.post.ping if event.mentioned else "idle",
        mentioned=event.mentioned or recipient in audience.followers,
        silenced=event.post.ping == "none",
    )
    ping = wanted if target.kind == "agent" and not stored.deleted else "none"
    if event.post.origin.machine == event.recipient.partition("/")[0]:
        conn.execute(
            "UPDATE message_origins SET relay_peer = ? WHERE message_id = ?",
            (event.group.home, message_id),
        )
    if recipient not in audience.receivers:
        return
    held = suppress_exact_opencode_holds(
        conn, hold_away({recipient: ping}, away_of(conn, [recipient], now))
    )
    insert_receipts(conn, stored, held, attached=False, inline_allowed=False)
    if stored.flagged:
        conn.execute(
            "UPDATE screening_audit SET recipients = (SELECT json_group_array(recipient)"
            " FROM (SELECT recipient FROM receipts WHERE message_id = ? ORDER BY recipient))"
            " WHERE attempt_id = ?",
            (message_id, message_id),
        )


def _receive_read(conn: sqlite3.Connection, event: GroupRead, peer: str) -> None:
    found = find_origin(conn, event.origin)
    if (
        _known_group(conn, event.group) is None
        or found is None
        or not record_group_read(conn, event, peer, found.message_id)
    ):
        raise _rejected("unknown_receipt")


def _receive_report(conn: sqlite3.Connection, event: GroupReport, machine: str) -> None:
    known = find_origin(conn, event.origin)
    stored = None if known is None else message(conn, known.message_id)
    previous = None if known is None else placement(conn, known.message_id)
    if (
        stored is None
        or previous is None
        or previous.submission is None
        or previous.instance != event.group.id
        or _known_group(conn, event.group) is None
        or wire_name(stored.sender, machine) != event.author
        or event.destination == event.author
    ):
        raise _rejected("unknown_receipt")
    destination = local_name(event.destination, machine)
    full = conn.execute(
        """SELECT 1 WHERE NOT EXISTS (
             SELECT 1 FROM group_reports WHERE message_id = :id AND reader = :destination
           ) AND EXISTS (
             SELECT 1 FROM group_reports WHERE message_id = :id LIMIT 1 OFFSET :last
           )""",
        {"id": stored.id, "destination": destination, "last": MAX_SETTLEMENT_AUDIENCE - 1},
    ).fetchone()
    if full is not None:
        raise _rejected("report_limit")
    conn.execute(
        """INSERT INTO group_reports (message_id, reader, state, error, read_at) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (message_id, reader) DO UPDATE SET state = excluded.state, error = excluded.error,
             read_at = coalesce(group_reports.read_at, excluded.read_at)
           WHERE group_reports.state = 'queued'
             OR (group_reports.state = excluded.state
               AND coalesce(excluded.error, '') NOT IN (SELECT value FROM json_each(?)))
             OR (group_reports.error IN (SELECT value FROM json_each(?))
               AND excluded.state = 'received')""",
        (
            stored.id,
            destination,
            event.delivery.state,
            event.delivery.error,
            event.read_at,
            json.dumps(UNCONFIRMED_ERRORS),
            json.dumps(UNCONFIRMED_ERRORS),
        ),
    )
    record_late_copy(conn, stored.id, destination, read=event.read_at is not None)


def group_lookup(conn: sqlite3.Connection, name: str, machine: str) -> dict[str, object]:
    group = current_group(conn, canonical_id(conn, f"group:{name}"))
    if group is None or group.key.home != machine or group.retired or not group.remote_open:
        raise _rejected("group_closed")
    return group.key.payload()


def receive_group(conn: sqlite3.Connection, event: GroupExchange, receiver: GroupReceiver) -> None:
    try:
        with durable_write(conn):
            pin_machine(conn, receiver.machine)
            if isinstance(event, GroupChange):
                _remote_change(conn, event, receiver)
            elif isinstance(event, GroupEdit):
                _remote_edit(conn, event, receiver)
            elif isinstance(event, GroupMetadata):
                _receive_metadata(conn, event, receiver)
            elif isinstance(event, GroupMembership):
                _receive_membership(conn, event, receiver)
            elif isinstance(event, GroupSubmission):
                _receive_post(conn, event, receiver)
            elif isinstance(event, GroupEvent):
                _receive_event(conn, event, receiver)
            elif isinstance(event, GroupRead):
                _receive_read(conn, event, receiver.peer)
            elif isinstance(event, GroupReport):
                _receive_report(conn, event, receiver.machine)
            else:
                raise _rejected("unsupported_operation")
    except CallboardError as error:
        if error.code in RETRYABLE_LIMITS:
            raise ExchangeError("temporary", str(error), code=error.code) from error
        raise
