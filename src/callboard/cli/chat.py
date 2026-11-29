import argparse
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import asdict, replace

from callboard.bellhop_client import Caller, resumed
from callboard.cli.context import (
    Admitted,
    Destination,
    admit,
    as_caller,
    bellhop,
    body_of,
    ring,
    settings,
)
from callboard.cli.presentation import diagnostic, emit
from callboard.cli.rendering import receipt_json
from callboard.conversations import (
    active_members,
    add_member,
    create_group,
    join_group,
    remove_member,
    require_member,
    require_participants,
)
from callboard.errors import CallboardError
from callboard.identity import validate_handle
from callboard.jsonout import ok_payload
from callboard.mail import MailEnvelope, addressees, reply_mail, require_mail_thread, send_mail
from callboard.messages import check_parent, send_direct, send_group
from callboard.models import SCREENING_WARNING, Attachment, Message, NewGroup, Receipt, Runtime
from callboard.receipts import receipts as receipts_of
from callboard.receipts import ring_level
from callboard.refs import dm_id, ref_of
from callboard.store import read_transaction


def _draft(
    conversation_id: str, sender: str, body: str, parent_id: str | None, runtime: Runtime
) -> Message:
    return Message(
        f"cb_{runtime.token()}", conversation_id, sender, body, parent_id, runtime.clock()
    )


def _sent_json(
    stored: Message, files: Sequence[Attachment], receipts: Sequence[Receipt]
) -> dict[str, object]:
    return {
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
    recipient = validate_handle(args.to.removeprefix("@"))
    body = body_of(args.text, runtime, attached=bool(args.attach))
    config = settings(runtime)
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        paused = time.monotonic()
        if recipient == caller.handle:
            raise CallboardError("cannot send a direct message to yourself", code="usage")
        require_participants(conn, [recipient])
        draft = _draft(dm_id(caller.handle, recipient), caller.handle, body, args.reply_to, runtime)
        check_parent(conn, draft.parent_id, draft.conversation_id)
        admitted = admit(conn, draft, Destination((recipient,)), args.attach, config, runtime)
        level = "none" if args.no_ping else ring_level(now=args.now)
        stored = send_direct(
            conn, draft, recipient, admitted.files, level=level, flag=admitted.flag
        )
        warnings, receipts = _after_commit(
            conn, stored, admitted.files, resumed(bell, paused), runtime
        )
    line = f"sent {stored.id} to @{recipient}"
    return _report(args, stored, admitted, receipts, warnings, line)


def _group_send(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_handle(args.name, "group")
    body = body_of(args.text, runtime, attached=bool(args.attach))
    config = settings(runtime)
    bell = bellhop(runtime, config)
    with as_caller(args, runtime, bell) as (conn, caller):
        paused = time.monotonic()
        draft = _draft(f"group:{name}", caller.handle, body, args.reply_to, runtime)
        with read_transaction(conn):
            require_member(conn, draft.conversation_id, caller.handle)
            check_parent(conn, draft.parent_id, draft.conversation_id)
            recipients = [
                handle
                for handle in active_members(conn, draft.conversation_id)
                if handle != caller.handle
            ]
        admitted = admit(conn, draft, Destination(recipients), args.attach, config, runtime)
        stored, tagged = send_group(conn, draft, admitted.files, now=args.now, flag=admitted.flag)
        warnings, receipts = _after_commit(
            conn, stored, admitted.files, resumed(bell, paused), runtime
        )
    mentions = f" (mentions {', '.join(f'@{handle}' for handle in tagged)})" if tagged else ""
    line = f"sent {stored.id} to {ref_of(stored.conversation_id, caller.handle)}{mentions}"
    return _report(args, stored, admitted, receipts, warnings, line)


def _group_create(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_handle(args.name, "group")
    handles = [validate_handle(handle, "--members") for handle in args.members]
    if not handles and not args.open:
        raise CallboardError("group create needs --members or --open", code="usage")
    with as_caller(args, runtime, bellhop(runtime, settings(runtime))) as (conn, caller):
        wanted = NewGroup(name, args.project, args.open)
        created = create_group(conn, wanted, caller.handle, handles, runtime.clock())
    everyone = sorted({caller.handle, *handles})
    payload = ok_payload(
        {
            "conversation": created.id,
            "name": created.name,
            "project": created.project,
            "open": args.open,
            "members": everyone,
        }
    )
    kind = "open; " if args.open else ""
    line = f"created {created.id} ({kind}members: {', '.join(everyone)})"
    emit(payload, [line], json_mode=args.json)
    return 0


def _group_join(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_handle(args.name, "group")
    with as_caller(args, runtime, bellhop(runtime, settings(runtime))) as (conn, caller):
        joined = join_group(conn, name, caller.handle, runtime.clock())
    line = f"joined group:{name}" if joined else f"{caller.handle} is already in group:{name}"
    payload = ok_payload(
        {"conversation": f"group:{name}", "handle": caller.handle, "joined": joined}
    )
    emit(payload, [line], json_mode=args.json)
    return 0


def _group_add(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_handle(args.name, "group")
    handle = validate_handle(args.handle)
    with as_caller(args, runtime, bellhop(runtime, settings(runtime))) as (conn, caller):
        added = add_member(conn, name, caller.handle, handle, runtime.clock())
    line = f"added {handle} to group:{name}" if added else f"{handle} is already in group:{name}"
    payload = ok_payload({"conversation": f"group:{name}", "handle": handle, "added": added})
    emit(payload, [line], json_mode=args.json)
    return 0


def _group_remove(args: argparse.Namespace, runtime: Runtime) -> int:
    name = validate_handle(args.name, "group")
    handle = validate_handle(args.handle)
    with as_caller(args, runtime, bellhop(runtime, settings(runtime))) as (conn, caller):
        emptied = remove_member(conn, name, caller.handle, handle)
    gone = [f"group:{name} had no members left and is gone; its name is free"] if emptied else []
    payload = ok_payload(
        {"conversation": f"group:{name}", "handle": handle, "group_deleted": emptied}
    )
    emit(payload, [f"removed {handle} from group:{name}", *gone], json_mode=args.json)
    return 0


GROUP_ACTIONS = {
    "add": _group_add,
    "create": _group_create,
    "join": _group_join,
    "remove": _group_remove,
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
