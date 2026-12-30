import argparse
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass, replace

from callboard.bellhop_client import Caller, resumed
from callboard.cli.context import (
    Admitted,
    Destination,
    admit,
    as_caller,
    bellhop,
    body_of,
    draft_of,
    group_attachment_guard,
    ring,
    screen_text,
    session_route,
    settings,
)
from callboard.cli.presentation import diagnostic, emit
from callboard.cli.rendering import (
    away_json,
    away_notice,
    delivery_json,
    effective_attention,
    group_info_json,
    group_info_lines,
    listed_group_json,
    listed_group_lines,
    receipt_json,
)
from callboard.config import Federation
from callboard.conversations import (
    active_members,
    attention_settings,
    canonical_id,
    clean_description,
    delete_group,
    group_info,
    list_groups,
    members,
    require_member,
    require_participants,
    visible_group_name,
)
from callboard.errors import CallboardError
from callboard.federation import queue_direct
from callboard.group_store import current_group
from callboard.group_wire import GROUP_LOOKUP, Change, GroupKey, wire_group
from callboard.groups import (
    MIXED_ATTACHMENTS,
    MembershipRequest,
    MembershipResult,
    change_group,
    describe_group,
    describe_screening_target,
    group_peer,
    rename_group,
    rename_target_name,
    send_to_group,
    start_group,
    start_screening_target,
)
from callboard.identity import (
    configured_agent,
    require_human,
    running_routes,
    validate_handle,
    validate_target,
)
from callboard.jsonout import ok_payload
from callboard.mail import MailEnvelope, addressees, reply_mail, require_mail_thread, send_mail
from callboard.mentions import BROADCASTS, Broadcast, broadcast
from callboard.messages import PostContext, check_parent, send_direct, visible_thread_of
from callboard.models import (
    SCREENING_WARNING,
    Attachment,
    ConfiguredAgent,
    Delivered,
    Message,
    NewGroup,
    Notification,
    Receipt,
    Ringing,
    RunningRoutes,
    Runtime,
)
from callboard.paths import store_path
from callboard.ping import NO_AWAY_POLICY, AwayPolicy
from callboard.receipts import receipts as receipts_of
from callboard.receipts import ring_level
from callboard.refs import MESSAGE_ID, dm_id, ref_of, split_qualified_name
from callboard.store import (
    check_dm_admission,
    check_machine,
    open_store,
    participant,
    read_transaction,
)
from callboard.text import one_line
from callboard.transport import ExchangeError, exchange


def _sent_json(
    stored: Message, files: Sequence[Attachment], receipts: Sequence[Receipt]
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": stored.id,
        "conversation": stored.conversation_id,
        "sender": stored.sender,
        "created_at": stored.created_at,
        "parent_id": stored.parent_id,
        **({"flagged": True} if stored.flagged else {}),
        "attachments": [
            {
                "id": file.id,
                "filename": file.filename,
                "media_type": file.media_type,
                "size": file.size,
            }
            for file in files
        ],
        "receipts": [receipt_json(receipt) for receipt in receipts],
    }
    if stored.group_position is not None:
        payload["group_position"] = stored.group_position
    if stored.submission is not None:
        payload["submission"] = delivery_json(stored.submission)
    if stored.thread_id is not None:
        payload["thread_id"] = stored.thread_id
    return payload


@dataclass(frozen=True)
class _Shown:
    viewer: str | None = None
    earlier: Sequence[str] = ()
    away: AwayPolicy = NO_AWAY_POLICY


def _after_commit(
    conn: sqlite3.Connection,
    stored: Message,
    files: Sequence[Attachment],
    bell: Caller,
    runtime: Runtime,
    view: _Shown = _Shown(),
) -> tuple[Message, list[str], list[Receipt]]:
    shown = replace(stored, thread_id=None)
    try:
        if view.viewer is not None:
            shown = replace(stored, thread_id=visible_thread_of(conn, stored.id, view.viewer))
        warnings = [
            *view.earlier,
            *ring(conn, stored.id, bell, runtime.clock(), runtime.trace, away=view.away),
        ]
        receipts = receipts_of(conn, stored.id)
        runtime.trace(
            "sent",
            message=stored.id,
            conversation=stored.conversation_id,
            sender=stored.sender,
            flagged=stored.flagged or None,
            receipts=[receipt_json(receipt) for receipt in receipts],
            warning_count=len(warnings) + stored.flagged or None,
        )
        return shown, warnings, receipts
    except (sqlite3.Error, OSError) as error:
        raise CallboardError(
            f"stored {stored.id}, then failed: {error}",
            code="store_unavailable",
            extra={"message": _sent_json(shown, files, [])},
        ) from error
    except Exception as error:
        raise CallboardError(
            f"stored {stored.id}, then failed: {type(error).__name__}: {error}",
            code="internal_error",
            extra={"message": _sent_json(shown, files, [])},
        ) from error
    except KeyboardInterrupt as error:
        raise CallboardError(
            f"stored {stored.id}, then interrupted",
            code="interrupted",
            extra={"message": _sent_json(shown, files, [])},
        ) from error


def _report(
    args: argparse.Namespace,
    delivered: Delivered,
    admitted: Admitted,
    receipts: Sequence[Receipt],
    warnings: Sequence[str],
    line: str,
) -> int:
    stored = delivered.message
    if stored.flagged:
        warnings = [SCREENING_WARNING, *warnings]
    for warning in warnings:
        diagnostic(warning)
    fields: dict[str, object] = {
        "message": _sent_json(stored, admitted.files, receipts),
        "away": [away_json(away) for away in delivered.notify_away],
    }
    if args.json and admitted.screening.model is not None:
        fields["screening"] = asdict(admitted.screening)
    payload = ok_payload(fields, warnings)
    notices = [away_notice(away, mailed=delivered.via_mail) for away in delivered.notify_away]
    emit(payload, [line, *notices], json_mode=args.json)
    return 0


def _may_be_empty(args: argparse.Namespace) -> bool:
    return bool(args.attach) or args.thread is not None


def _unheard(seen_thread: str | None, receipts: Sequence[Receipt]) -> list[str]:
    if seen_thread is None or receipts:
        return []
    return [f"nobody follows thread {seen_thread}; @mention a handle to reach them"]


def _with_subject(subject: str | None, body: str) -> str:
    if subject is None:
        return body
    line = subject.strip()
    if len(line.splitlines()) != 1:
        raise CallboardError("--thread: the subject must be one non-empty line", code="usage")
    if MESSAGE_ID.fullmatch(line):
        raise CallboardError(
            "--thread takes a subject; to reply in a thread use --reply-to MESSAGE", code="usage"
        )
    return f"{line}\n\n{body}" if body.strip() else line


def _dm_recipient(
    conn: sqlite3.Connection, recipient: str, *, remote: bool, bell: Caller
) -> ConfiguredAgent | None:
    if remote:
        require_participants(conn, [recipient])
        return None
    existing = participant(conn, recipient, include_pruned=True)
    if existing is not None:
        if existing.pruned_at is not None:
            raise CallboardError(f"no participant '{recipient}'", code="unknown_handle")
        return None
    if recipient in BROADCASTS:
        raise CallboardError(f"no participant '{recipient}'", code="unknown_handle")
    candidate = configured_agent(bell, recipient)
    if candidate is None:
        raise CallboardError(f"no participant '{recipient}'", code="unknown_handle")
    check_dm_admission(conn, candidate)
    return candidate


def dm(args: argparse.Namespace, runtime: Runtime) -> int:
    recipient = validate_target(args.to.removeprefix("@"))
    remote = split_qualified_name(recipient)
    if remote is not None and args.attach:
        raise CallboardError("federated direct messages do not support attachments", code="usage")
    body = _with_subject(args.thread, body_of(args.text, runtime, attached=_may_be_empty(args)))
    config = settings(runtime)
    federation = config.federation
    if remote is not None and (
        federation is None or not any(peer.name == remote[0] for peer in federation.peers)
    ):
        raise CallboardError(f"unknown federation peer '{remote[0]}'", code="unknown_handle")
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        if recipient == caller.handle:
            raise CallboardError("cannot send a direct message to yourself", code="usage")
        admit_recipient = _dm_recipient(conn, recipient, remote=remote is not None, bell=bell)
        paused = time.monotonic()
        draft = draft_of(
            dm_id(caller.handle, recipient),
            caller.handle,
            body,
            args.reply_to,
            runtime,
            session_route(args, runtime, caller),
        )
        check_parent(conn, draft.parent_id, draft.conversation_id, caller=caller.handle)
        admitted = admit(conn, draft, Destination((recipient,)), args.attach, config, runtime)
        if remote is not None and federation is not None:
            ping: Notification = "none" if args.no_ping else ring_level(now=args.now)
            delivered = Delivered(
                queue_direct(
                    conn,
                    federation.machine,
                    draft,
                    recipient,
                    ping=ping,
                    flag=admitted.flag,
                )
            )
        else:
            delivered = send_direct(
                conn,
                draft,
                admit_recipient or recipient,
                admitted.files,
                ringing=Ringing(now=args.now, silenced=args.no_ping),
                flag=admitted.flag,
            )
        shown, warnings, receipts = _after_commit(
            conn,
            delivered.message,
            admitted.files,
            resumed(bell, paused),
            runtime,
            _Shown(viewer=caller.handle),
        )
        delivered = replace(delivered, message=shown)
    if remote is None:
        warnings = [*warnings, *_unheard(delivered.message.thread_id, receipts)]
    line = f"{'sent' if remote is None else 'queued'} {delivered.message.id} to @{recipient}"
    return _report(args, delivered, admitted, receipts, warnings, line)


def _group_recipients(conn: sqlite3.Connection, draft: Message, *, attached: bool) -> list[str]:
    with read_transaction(conn):
        group = current_group(conn, draft.conversation_id)
        if group is not None and group.retired:
            raise CallboardError(
                f"no conversation {draft.conversation_id}", code="conversation_not_found"
            )
        require_member(conn, draft.conversation_id, draft.sender)
        if attached and group is not None and group.shared:
            raise CallboardError(MIXED_ATTACHMENTS, code="usage")
        check_parent(conn, draft.parent_id, draft.conversation_id, caller=draft.sender)
        return [
            handle
            for handle in active_members(conn, draft.conversation_id)
            if handle != draft.sender
        ]


def _here_routes(reach: Broadcast | None, bell: Caller) -> tuple[RunningRoutes, list[str]]:
    if reach != "here":
        return RunningRoutes(), []
    try:
        routes, warnings = running_routes(bell)
    except CallboardError as error:
        return RunningRoutes(), [
            f"cannot list running sessions: {error}; @here mentions no one on this machine"
        ]
    return routes, [f"@here: {warning}" for warning in warnings]


def _mention_note(reach: Broadcast | None, tagged: Sequence[str], *, queued: bool) -> str:
    handles = ", ".join(f"@{handle}" for handle in tagged)
    if reach is None or queued:
        return f" (mentions {handles})" if tagged else ""
    return f" (@{reach}, mentions {handles or 'no one'})"


def _group_send(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_target(args.name, "group")
    if args.attach and "/" in name:
        raise CallboardError(MIXED_ATTACHMENTS, code="usage")
    body = _with_subject(args.thread, body_of(args.text, runtime, attached=_may_be_empty(args)))
    config = settings(runtime)
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        name = visible_group_name(conn, name, caller.handle)
        reach = broadcast(body)
        running, lookup = _here_routes(None if "/" in name else reach, bell)
        paused = time.monotonic()
        draft = draft_of(
            f"group:{name}",
            caller.handle,
            body,
            args.reply_to,
            runtime,
            session_route(args, runtime, caller),
        )
        with group_attachment_guard(runtime) if args.attach else nullcontext():
            recipients = _group_recipients(conn, draft, attached=bool(args.attach))
            admitted = admit(conn, draft, Destination(recipients), args.attach, config, runtime)
            delivered = send_to_group(
                conn,
                draft,
                admitted.files,
                config.federation,
                now=args.now,
                context=PostContext(admitted.flag, running, config.away.allow_group_rings),
            )
        away_policy = AwayPolicy(
            config.away.allow_group_rings,
            (lambda: settings(runtime).away.allow_group_rings)
            if config.away.allow_group_rings
            else None,
        )
        stored, warnings, receipts = _after_commit(
            conn,
            delivered.message,
            admitted.files,
            resumed(bell, paused),
            runtime,
            _Shown(viewer=caller.handle, earlier=lookup, away=away_policy),
        )
        delivered = replace(delivered, message=stored)
        tagged = delivered.tagged
    queued = stored.submission is not None
    mentions = _mention_note(reach, tagged, queued=queued)
    verb = "queued" if queued else "sent"
    if not queued:
        warnings = [*warnings, *_unheard(stored.thread_id, receipts)]
    line = f"{verb} {stored.id} to {ref_of(stored.conversation_id, caller.handle)}{mentions}"
    return _report(args, delivered, admitted, receipts, warnings, line)


def _group_create(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_handle(args.name, "group")
    handles = [validate_target(handle, "--members") for handle in args.members]
    if not handles and not (args.open or args.remote_open):
        raise CallboardError("group create needs --members or --open", code="usage")
    description = clean_description(args.description)
    wanted = NewGroup(name, args.project, args.open, args.remote_open, description)
    config = settings(runtime)
    with as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller):
        if description is not None:
            with read_transaction(conn):
                target = start_screening_target(
                    conn, wanted, caller.handle, handles, config.federation
                )
            attempt = draft_of(target.conversation_id, caller.handle, description, None, runtime)
            screen_text(conn, attempt, target.recipients, config, runtime, "description")
        with group_attachment_guard(runtime):
            created, everyone = start_group(
                conn, wanted, caller, handles, runtime.clock(), config.federation
            )
    fields: dict[str, object] = {
        "conversation": created.id,
        "name": created.name,
        "project": created.project,
        "description": created.description,
        "open": args.open,
        "members": everyone,
    }
    if args.remote_open:
        fields["remote_open"] = True
    payload = ok_payload(fields)
    kind = ("open; " if args.open else "") + ("remote open; " if args.remote_open else "")
    line = f"created {created.id} ({kind}members: {', '.join(everyone)})"
    emit(payload, [line], json_mode=args.json)
    return 0


def _join_key(name: str, federation: Federation | None, cached: GroupKey | None) -> GroupKey | None:
    remote = split_qualified_name(name)
    if remote is None:
        return None
    host, group = remote
    if federation is None:
        raise CallboardError(
            "configure federation before joining a remote group", code="invalid_config"
        )
    peer = group_peer(federation, host)
    try:
        return wire_group(exchange(peer, federation.machine, GROUP_LOOKUP, {"name": group}), host)
    except ExchangeError as error:
        if cached is not None and error.kind in ("dial", "timeout"):
            return cached
        if error.kind == "rejected" and error.code == "group_closed":
            raise CallboardError(
                f"group:{name} is not open to remote joins", code="group_closed"
            ) from error
        raise CallboardError(
            f"could not resolve group:{name}: {error}", code="federation_failed"
        ) from error


def _group_change(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_target(args.name, "group")
    action: Change = args.action
    config = settings(runtime)
    with as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller):
        target = caller.handle if action == "join" else validate_target(args.handle)
        join = None
        if action == "join" and "/" in name:
            with read_transaction(conn):
                visible = visible_group_name(conn, name, caller.handle)
                alias = f"group:{visible}"
                needs_lookup = caller.handle not in members(conn, alias)
                cached = None
                if needs_lookup:
                    if config.federation is not None:
                        check_machine(conn, config.federation.machine)
                    current = current_group(conn, canonical_id(conn, alias))
                    cached = (
                        current.key
                        if current is not None and current.remote_open and not current.retired
                        else None
                    )
            if needs_lookup:
                join = _join_key(name, config.federation, cached)
        requested = MembershipRequest(name, caller, action, target, runtime.clock(), join)
        local_edit = "/" not in name and action != "join"
        with group_attachment_guard(runtime) if local_edit else nullcontext():
            result = change_group(conn, requested, config.federation)
    if config.federation is not None:
        target = target.removeprefix(f"{config.federation.machine}/")
    line, fields = _group_change_result(target, action, result)
    emit(
        ok_payload({"conversation": result.conversation_id, "handle": target, **fields}),
        line.splitlines(),
        json_mode=args.json,
    )
    return 0


def _group_change_result(
    target: str,
    action: Change,
    result: MembershipResult,
) -> tuple[str, dict[str, object]]:
    alias = result.conversation_id
    if result.id is not None:
        return f"queued {action} for {target} at {alias}", {"queued": True, "id": result.id}
    if action == "join":
        line = f"joined {alias}" if result.changed else f"{target} is already in {alias}"
        return line, {"joined": result.changed}
    if action == "add":
        line = f"added {target} to {alias}" if result.changed else f"{target} is already in {alias}"
        return line, {"added": result.changed}
    gone = f"\n{alias} had no members left and is gone; its name is free" if result.retired else ""
    return f"removed {target} from {alias}{gone}", {"group_deleted": result.retired}


def _group_list(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller), read_transaction(conn):
        groups = list_groups(
            conn, caller.handle, project=args.project, include_archived=args.include_archived
        )
        explicit = {found.id: level for found, level in attention_settings(conn, caller.handle)}
    payload = ok_payload(
        {
            "groups": [
                listed_group_json(
                    item,
                    caller.handle,
                    effective_attention(item.conversation, explicit) if item.joined else None,
                )
                for item in groups
            ]
        }
    )
    emit(payload, listed_group_lines(groups, caller.handle), json_mode=args.json)
    return 0


def _group_target(name: str) -> str:
    return f"group:{validate_target(name, 'group')}"


def _group_info(args: argparse.Namespace, runtime: Runtime) -> int:
    shown = _group_target(args.name)
    with as_caller(args, runtime, bellhop(runtime, settings(runtime))) as (conn, caller):
        info = group_info(conn, shown, caller.handle)
    emit(ok_payload({"group": group_info_json(info)}), group_info_lines(info), json_mode=args.json)
    return 0


def _group_remove(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.force:
        return _group_delete(args, runtime, _group_target(args.name))
    if args.handle is None:
        raise CallboardError(
            "group remove needs HANDLE, or --force to delete the group", code="usage"
        )
    return _group_change(args, runtime)


def _group_delete(args: argparse.Namespace, runtime: Runtime, shown: str) -> int:
    if args.handle is not None:
        raise CallboardError("--force deletes the whole group; it takes no HANDLE", code="usage")
    if not args.as_handle:
        raise CallboardError("--force needs --as HUMAN", code="usage")
    with closing(open_store(store_path(runtime.env))) as conn:
        require_human(conn, args.as_handle, "group remove --force")
        deleted = delete_group(conn, shown)
    payload = ok_payload(
        {
            "conversation": deleted.conversation_id,
            "group_deleted": True,
            "messages": deleted.messages,
        }
    )
    noun = "message" if deleted.messages == 1 else "messages"
    emit(
        payload,
        [f"deleted {deleted.conversation_id} and its {deleted.messages} {noun}"],
        json_mode=args.json,
    )
    return 0


def _group_leave(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_target(args.name, "group")
    config = settings(runtime)
    with as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller):
        requested = MembershipRequest(name, caller, "remove", caller.handle, runtime.clock(), None)
        with nullcontext() if "/" in name else group_attachment_guard(runtime):
            result = change_group(conn, requested, config.federation)
    alias = result.conversation_id
    fields: dict[str, object] = {"conversation": alias, "handle": caller.handle}
    if result.id is not None:
        lines = [f"queued leave for {caller.handle} at {alias}"]
        fields.update(queued=True, id=result.id)
    else:
        gone = [f"{alias} had no members left and is gone; its name is free"]
        lines = [f"left {alias}", *(gone if result.retired else [])]
        fields["group_deleted"] = result.retired
    emit(ok_payload(fields), lines, json_mode=args.json)
    return 0


def _group_rename(args: argparse.Namespace, runtime: Runtime) -> int:
    shown = _group_target(args.name)
    new_name = rename_target_name(shown, args.new_name)
    config = settings(runtime)
    with as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller):
        result = rename_group(conn, shown, caller.handle, new_name, config.federation)
    if result.queued_id is not None:
        payload = ok_payload(
            {
                "conversation": result.conversation_id,
                "new_name": result.new_name,
                "queued": True,
                "id": result.queued_id,
            }
        )
        line = f"queued rename for {result.conversation_id} to group:{result.new_name}"
        emit(payload, [line], json_mode=args.json)
        return 0
    payload = ok_payload(
        {
            "conversation": result.conversation_id,
            "previous": result.previous,
            "aliases": list(result.aliases),
        }
    )
    line = (
        f"{result.conversation_id} already has that name"
        if result.conversation_id == result.previous
        else f"renamed {result.previous} to {result.conversation_id};"
        f" {result.previous} still resolves"
    )
    emit(payload, [line], json_mode=args.json)
    return 0


def _group_describe(args: argparse.Namespace, runtime: Runtime) -> int:
    shown = _group_target(args.name)
    description = clean_description(args.text)
    config = settings(runtime)
    with as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller):
        if description is not None:
            with read_transaction(conn):
                target = describe_screening_target(conn, shown, caller.handle, config.federation)
            attempt = draft_of(target.conversation_id, caller.handle, description, None, runtime)
            screen_text(conn, attempt, target.recipients, config, runtime, "description")
        result = describe_group(conn, shown, caller.handle, description, config.federation)
    if result.queued_id is not None:
        payload = ok_payload(
            {
                "conversation": result.conversation_id,
                "description": result.description,
                "queued": True,
                "id": result.queued_id,
            }
        )
        line = f"queued describe for {result.conversation_id}"
        emit(payload, [line], json_mode=args.json)
        return 0
    payload = ok_payload(
        {"conversation": result.conversation_id, "description": result.description}
    )
    line = (
        f"cleared the description of {result.conversation_id}"
        if result.description is None
        else f"described {result.conversation_id}: {one_line(result.description)}"
    )
    emit(payload, [line], json_mode=args.json)
    return 0


GROUP_ACTIONS = {
    "add": _group_change,
    "create": _group_create,
    "describe": _group_describe,
    "info": _group_info,
    "join": _group_change,
    "leave": _group_leave,
    "list": _group_list,
    "remove": _group_remove,
    "rename": _group_rename,
    "send": _group_send,
}


def group(args: argparse.Namespace, runtime: Runtime) -> int:
    return GROUP_ACTIONS[args.action](args, runtime)


def _mail_send(args: argparse.Namespace, runtime: Runtime) -> int:
    subject = args.subject.strip()
    if not subject:
        raise CallboardError("--subject must not be empty", code="usage")
    to = [validate_handle(handle, "--to") for handle in args.to]
    cc = [validate_handle(handle, "--cc") for handle in args.cc]
    body = body_of(args.text, runtime, attached=bool(args.attach))
    config = settings(runtime)
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        paused = time.monotonic()
        draft = draft_of(
            "", caller.handle, body, None, runtime, session_route(args, runtime, caller)
        )
        draft = replace(draft, conversation_id=f"mail:{runtime.token()}")
        roles = addressees(caller.handle, to, cc)
        recipients = sorted(roles)
        require_participants(conn, recipients)
        admitted = admit(
            conn, draft, Destination(recipients, subject), args.attach, config, runtime
        )
        delivered = send_mail(
            conn,
            draft,
            MailEnvelope(subject, roles),
            admitted.files,
            urgent=args.urgent,
            flag=admitted.flag,
        )
        _, warnings, receipts = _after_commit(
            conn, delivered.message, admitted.files, resumed(bell, paused), runtime
        )
    line = f"sent {delivered.message.id} to {delivered.message.conversation_id}"
    return _report(args, delivered, admitted, receipts, warnings, line)


def _mail_reply(args: argparse.Namespace, runtime: Runtime) -> int:
    body = body_of(args.text, runtime, attached=bool(args.attach))
    config = settings(runtime)
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        paused = time.monotonic()
        with read_transaction(conn):
            thread, recipients = require_mail_thread(conn, args.message_id, caller.handle)
        draft = draft_of(
            thread.id,
            caller.handle,
            body,
            args.message_id,
            runtime,
            session_route(args, runtime, caller),
        )
        admitted = admit(
            conn, draft, Destination(recipients, thread.subject), args.attach, config, runtime
        )
        delivered = reply_mail(conn, draft, admitted.files, urgent=args.urgent, flag=admitted.flag)
        _, warnings, receipts = _after_commit(
            conn, delivered.message, admitted.files, resumed(bell, paused), runtime
        )
    line = f"sent {delivered.message.id} to {delivered.message.conversation_id}"
    return _report(args, delivered, admitted, receipts, warnings, line)


MAIL_ACTIONS = {"reply": _mail_reply, "send": _mail_send}


def mail(args: argparse.Namespace, runtime: Runtime) -> int:
    return MAIL_ACTIONS[args.action](args, runtime)
