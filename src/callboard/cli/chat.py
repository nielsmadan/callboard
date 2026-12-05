import argparse
import sqlite3
import time
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import asdict, replace

from callboard.bellhop_client import Caller, resumed
from callboard.cli.context import (
    Admitted,
    Destination,
    admit,
    as_caller,
    bellhop,
    body_of,
    group_attachment_guard,
    ring,
    settings,
)
from callboard.cli.presentation import diagnostic, emit
from callboard.cli.rendering import (
    delivery_json,
    listed_group_json,
    listed_group_lines,
    receipt_json,
)
from callboard.config import Federation
from callboard.conversations import (
    active_members,
    list_groups,
    members,
    require_member,
    require_participants,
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
    group_peer,
    send_to_group,
    start_group,
)
from callboard.identity import validate_handle, validate_target
from callboard.jsonout import ok_payload
from callboard.mail import MailEnvelope, addressees, reply_mail, require_mail_thread, send_mail
from callboard.messages import check_parent, send_direct
from callboard.models import (
    SCREENING_WARNING,
    Attachment,
    Message,
    NewGroup,
    Notification,
    Receipt,
    Runtime,
)
from callboard.receipts import receipts as receipts_of
from callboard.receipts import ring_level
from callboard.refs import dm_id, ref_of, split_qualified_name
from callboard.store import check_machine, read_transaction
from callboard.transport import ExchangeError, exchange


def _draft(
    conversation_id: str, sender: str, body: str, parent_id: str | None, runtime: Runtime
) -> Message:
    return Message(
        f"cb_{runtime.token()}", conversation_id, sender, body, parent_id, runtime.clock()
    )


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
    return payload


def _after_commit(
    conn: sqlite3.Connection,
    stored: Message,
    files: Sequence[Attachment],
    bell: Caller,
    runtime: Runtime,
) -> tuple[list[str], list[Receipt]]:
    try:
        warnings = ring(conn, stored.id, bell, runtime.clock())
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
        return warnings, receipts
    except (sqlite3.Error, OSError) as error:
        raise CallboardError(
            f"stored {stored.id}, then failed: {error}",
            code="store_unavailable",
            extra={"message": _sent_json(stored, files, [])},
        ) from error
    except Exception as error:
        raise CallboardError(
            f"stored {stored.id}, then failed: {type(error).__name__}: {error}",
            code="internal_error",
            extra={"message": _sent_json(stored, files, [])},
        ) from error
    except KeyboardInterrupt as error:
        raise CallboardError(
            f"stored {stored.id}, then interrupted",
            code="interrupted",
            extra={"message": _sent_json(stored, files, [])},
        ) from error


def _report(
    args: argparse.Namespace,
    stored: Message,
    admitted: Admitted,
    receipts: Sequence[Receipt],
    warnings: Sequence[str],
    line: str,
) -> int:
    if stored.flagged:
        warnings = [SCREENING_WARNING, *warnings]
    for warning in warnings:
        diagnostic(warning)
    fields: dict[str, object] = {"message": _sent_json(stored, admitted.files, receipts)}
    if args.json and admitted.screening.model is not None:
        fields["screening"] = asdict(admitted.screening)
    payload = ok_payload(fields, warnings)
    emit(payload, [line], json_mode=args.json)
    return 0


def dm(args: argparse.Namespace, runtime: Runtime) -> int:
    recipient = validate_target(args.to.removeprefix("@"))
    remote = split_qualified_name(recipient)
    if remote is not None and args.attach:
        raise CallboardError("federated direct messages do not support attachments", code="usage")
    body = body_of(args.text, runtime, attached=bool(args.attach))
    config = settings(runtime)
    federation = config.federation
    if remote is not None and (
        federation is None or not any(peer.name == remote[0] for peer in federation.peers)
    ):
        raise CallboardError(f"unknown federation peer '{remote[0]}'", code="unknown_handle")
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        paused = time.monotonic()
        if recipient == caller.handle:
            raise CallboardError("cannot send a direct message to yourself", code="usage")
        require_participants(conn, [recipient])
        draft = _draft(dm_id(caller.handle, recipient), caller.handle, body, args.reply_to, runtime)
        check_parent(conn, draft.parent_id, draft.conversation_id, caller=caller.handle)
        admitted = admit(conn, draft, Destination((recipient,)), args.attach, config, runtime)
        ping: Notification = "none" if args.no_ping else ring_level(now=args.now)
        if remote is not None and federation is not None:
            stored = queue_direct(
                conn,
                federation.machine,
                draft,
                recipient,
                ping=ping,
                flag=admitted.flag,
            )
        else:
            stored = send_direct(
                conn,
                draft,
                recipient,
                admitted.files,
                level=ping,
                flag=admitted.flag,
            )
        warnings, receipts = _after_commit(
            conn, stored, admitted.files, resumed(bell, paused), runtime
        )
    line = f"{'sent' if remote is None else 'queued'} {stored.id} to @{recipient}"
    return _report(args, stored, admitted, receipts, warnings, line)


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


def _group_send(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_target(args.name, "group")
    if args.attach and "/" in name:
        raise CallboardError(MIXED_ATTACHMENTS, code="usage")
    body = body_of(args.text, runtime, attached=bool(args.attach))
    config = settings(runtime)
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        paused = time.monotonic()
        draft = _draft(f"group:{name}", caller.handle, body, args.reply_to, runtime)
        with group_attachment_guard(runtime) if args.attach else nullcontext():
            recipients = _group_recipients(conn, draft, attached=bool(args.attach))
            admitted = admit(conn, draft, Destination(recipients), args.attach, config, runtime)
            stored, tagged = send_to_group(
                conn,
                draft,
                admitted.files,
                config.federation,
                now=args.now,
                flag=admitted.flag,
            )
        warnings, receipts = _after_commit(
            conn, stored, admitted.files, resumed(bell, paused), runtime
        )
    mentions = f" (mentions {', '.join(f'@{handle}' for handle in tagged)})" if tagged else ""
    verb = "queued" if stored.submission is not None else "sent"
    line = f"{verb} {stored.id} to {ref_of(stored.conversation_id, caller.handle)}{mentions}"
    return _report(args, stored, admitted, receipts, warnings, line)


def _group_create(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_handle(args.name, "group")
    handles = [validate_target(handle, "--members") for handle in args.members]
    if not handles and not (args.open or args.remote_open):
        raise CallboardError("group create needs --members or --open", code="usage")
    config = settings(runtime)
    with (
        as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller),
        group_attachment_guard(runtime),
    ):
        wanted = NewGroup(name, args.project, args.open, args.remote_open)
        created, everyone = start_group(
            conn, wanted, caller, handles, runtime.clock(), config.federation
        )
    fields: dict[str, object] = {
        "conversation": created.id,
        "name": created.name,
        "project": created.project,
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
        key = wire_group(exchange(peer, federation.machine, GROUP_LOOKUP, {"name": group}), host)
        if key.name != group:
            raise ExchangeError("protocol", "group lookup returned a different group")
        return key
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
    alias = f"group:{name}"
    with as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller):
        target = caller.handle if action == "join" else validate_target(args.handle)
        join = None
        if action == "join" and "/" in name and caller.handle not in members(conn, alias):
            if config.federation is not None:
                check_machine(conn, config.federation.machine)
            current = current_group(conn, alias)
            cached = (
                current.key
                if current is not None and current.remote_open and not current.retired
                else None
            )
            join = _join_key(name, config.federation, cached)
        requested = MembershipRequest(name, caller, action, target, runtime.clock(), join)
        local_edit = "/" not in name and action != "join"
        with group_attachment_guard(runtime) if local_edit else nullcontext():
            result = change_group(conn, requested, config.federation)
    if config.federation is not None:
        target = target.removeprefix(f"{config.federation.machine}/")
    line, fields = _group_change_result(alias, target, action, result)
    emit(
        ok_payload({"conversation": alias, "handle": target, **fields}),
        line.splitlines(),
        json_mode=args.json,
    )
    return 0


def _group_change_result(
    alias: str,
    target: str,
    action: Change,
    result: MembershipResult,
) -> tuple[str, dict[str, object]]:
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
    payload = ok_payload({"groups": [listed_group_json(item, caller.handle) for item in groups]})
    emit(payload, listed_group_lines(groups, caller.handle), json_mode=args.json)
    return 0


GROUP_ACTIONS = {
    "add": _group_change,
    "create": _group_create,
    "join": _group_change,
    "list": _group_list,
    "remove": _group_change,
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
        draft = _draft("", caller.handle, body, None, runtime)
        draft = replace(draft, conversation_id=f"mail:{runtime.token()}")
        roles = addressees(caller.handle, to, cc)
        recipients = sorted(roles)
        require_participants(conn, recipients)
        admitted = admit(
            conn, draft, Destination(recipients, subject), args.attach, config, runtime
        )
        stored = send_mail(
            conn,
            draft,
            MailEnvelope(subject, roles),
            admitted.files,
            urgent=args.urgent,
            flag=admitted.flag,
        )
        warnings, receipts = _after_commit(
            conn, stored, admitted.files, resumed(bell, paused), runtime
        )
    line = f"sent {stored.id} to {stored.conversation_id}"
    return _report(args, stored, admitted, receipts, warnings, line)


def _mail_reply(args: argparse.Namespace, runtime: Runtime) -> int:
    body = body_of(args.text, runtime, attached=bool(args.attach))
    config = settings(runtime)
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        paused = time.monotonic()
        with read_transaction(conn):
            thread, recipients = require_mail_thread(conn, args.message_id, caller.handle)
        draft = _draft(thread.id, caller.handle, body, args.message_id, runtime)
        admitted = admit(
            conn, draft, Destination(recipients, thread.subject), args.attach, config, runtime
        )
        stored = reply_mail(conn, draft, admitted.files, urgent=args.urgent, flag=admitted.flag)
        warnings, receipts = _after_commit(
            conn, stored, admitted.files, resumed(bell, paused), runtime
        )
    line = f"sent {stored.id} to {stored.conversation_id}"
    return _report(args, stored, admitted, receipts, warnings, line)


MAIL_ACTIONS = {"reply": _mail_reply, "send": _mail_send}


def mail(args: argparse.Namespace, runtime: Runtime) -> int:
    return MAIL_ACTIONS[args.action](args, runtime)
