import argparse
import os
import shutil
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal

from callboard.attachments import attachment as attachment_of
from callboard.attachments import attachments_of
from callboard.bellhop_client import Caller
from callboard.cli.context import as_caller, bellhop, settings
from callboard.cli.invitations import invitation_receipts, read_invitation
from callboard.cli.presentation import diagnostic, emit
from callboard.cli.rendering import (
    attachment_json,
    inbox_json,
    inbox_lines,
    listed_json,
    listed_lines,
    message_json,
    messages_json,
    messages_lines,
    receipt_json,
    receipt_lines,
    search_json,
    search_lines,
    submission_line,
)
from callboard.conversations import list_conversations
from callboard.errors import CallboardError
from callboard.jsonout import ok_payload
from callboard.messages import history as history_of
from callboard.messages import read_conversation, read_message, require_message, search_messages
from callboard.models import (
    SCREENING_SUBJECT_WARNING,
    SCREENING_WARNING,
    Attachment,
    Conversation,
    Message,
    Runtime,
    SearchQuery,
)
from callboard.paths import attachments_dir
from callboard.ping import refresh
from callboard.receipts import inbox as inbox_of
from callboard.receipts import receipts as receipts_of
from callboard.refs import INVITATION_ID, ConversationRef, parse_ref, ref_of
from callboard.store import read_transaction
from callboard.text import one_line


def _refresh(
    conn: sqlite3.Connection,
    scope: Literal["recipient", "message"],
    value: str,
    bell: Caller,
    now: str,
) -> list[str]:
    warnings = refresh(conn, scope, value, bell, now)
    for warning in warnings:
        diagnostic(warning)
    return warnings


def inbox(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        warnings = _refresh(conn, "recipient", caller.handle, bell, runtime.clock())
        entries = inbox_of(conn, caller.handle)
    me = caller.handle
    payload = ok_payload({"conversations": [inbox_json(entry, me) for entry in entries]}, warnings)
    emit(payload, inbox_lines(entries, me), json_mode=args.json)
    return 0


def conversations(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller), read_transaction(conn):
        found = list_conversations(conn, caller.handle, include_archived=args.include_archived)
    me = caller.handle
    payload = ok_payload({"conversations": [listed_json(item, me) for item in found]})
    emit(payload, listed_lines(found, me), json_mode=args.json)
    return 0


def _check_search(args: argparse.Namespace) -> None:
    if not args.query.strip():
        raise CallboardError("empty search; pass the text to find", code="usage")
    if args.since is not None and args.before is not None and args.since >= args.before:
        raise CallboardError(
            f"--since {args.since} must be earlier than --before {args.before}", code="usage"
        )


def _scope(text: str, caller: str) -> str:
    try:
        ref = parse_ref(text, caller)
    except CallboardError:
        ref = None
    if not isinstance(ref, ConversationRef):
        raise CallboardError(
            f"--in: '{text}' is not a conversation; use @handle, group:<name> or mail:<id>",
            code="usage",
        )
    return ref.conversation_id


def search(args: argparse.Namespace, runtime: Runtime) -> int:
    _check_search(args)
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller), read_transaction(conn):
        query = SearchQuery(
            text=args.query,
            conversation_id=None if args.scope is None else _scope(args.scope, caller.handle),
            sender=args.sender,
            since=args.since,
            before=args.before,
            has_attachment=args.has_attachment,
            include_archived=args.include_archived,
            limit=args.limit,
        )
        hits = search_messages(conn, caller.handle, query)
    me = caller.handle
    payload = ok_payload({"matches": [search_json(hit, me, needle=args.query) for hit in hits]})
    emit(payload, search_lines(hits, me, needle=args.query), json_mode=args.json)
    return 0


def _show_messages(
    args: argparse.Namespace,
    conversation: Conversation,
    caller: str,
    items: Sequence[Message],
    files: Mapping[str, Sequence[Attachment]],
    directory: Path,
) -> int:
    label = ref_of(conversation.id, caller)
    fields: dict[str, object] = {"ref": label}
    if args.command == "read":
        fields["peek"] = args.peek
    warnings: list[str] = []
    lines: list[str] = []
    if conversation.subject_flagged and conversation.subject is not None:
        fields.update(subject_flagged=True, subject=conversation.subject)
        warnings.append(SCREENING_SUBJECT_WARNING)
        lines.extend((SCREENING_SUBJECT_WARNING, f"subject: {one_line(conversation.subject)}"))
        if args.json:
            diagnostic(SCREENING_SUBJECT_WARNING)
    fields["messages"] = messages_json(items, files, directory)
    empty = "no unread messages" if args.command == "read" else "no messages"
    lines.extend(messages_lines(items, files, directory) or [f"{empty} in {label}"])
    emit(ok_payload(fields, warnings), lines, json_mode=args.json)
    return 0


def read(args: argparse.Namespace, runtime: Runtime) -> int:
    if INVITATION_ID.fullmatch(args.ref):
        return read_invitation(args, runtime)
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        ref = parse_ref(args.ref, caller.handle)
        now = runtime.clock()
        if isinstance(ref, ConversationRef):
            conversation, items = read_conversation(
                conn, ref.conversation_id, caller.handle, now, peek=args.peek
            )
        else:
            conversation, found = read_message(
                conn, ref.message_id, caller.handle, now, peek=args.peek
            )
            items = [found]
        files = attachments_of(conn, [item.id for item in items])
    return _show_messages(
        args, conversation, caller.handle, items, files, attachments_dir(runtime.env)
    )


def history(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller), read_transaction(conn):
        ref = parse_ref(args.ref, caller.handle)
        if isinstance(ref, ConversationRef):
            conversation_id, anchor = ref.conversation_id, None
        else:
            thread, found = require_message(conn, ref.message_id, caller.handle)
            conversation_id, anchor = thread.id, found.id
        conversation, items = history_of(
            conn, conversation_id, args.limit, caller.handle, anchor=anchor
        )
        files = attachments_of(conn, [item.id for item in items])
    return _show_messages(
        args, conversation, caller.handle, items, files, attachments_dir(runtime.env)
    )


def receipts(args: argparse.Namespace, runtime: Runtime) -> int:
    if INVITATION_ID.fullmatch(args.message_id):
        return invitation_receipts(args, runtime)
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        _, found = require_message(conn, args.message_id, caller.handle)
        warnings = _refresh(conn, "message", found.id, bell, runtime.clock())
        items = receipts_of(conn, found.id)
        files = [] if found.flagged else attachments_of(conn, [found.id])[found.id]
    if found.flagged:
        diagnostic(SCREENING_WARNING)
        warnings = [SCREENING_WARNING, *warnings]
        found = replace(found, body="")
    directory = attachments_dir(runtime.env)
    payload = ok_payload(
        {
            "message": message_json(found, files, directory),
            "receipts": [receipt_json(item) for item in items],
        },
        warnings,
    )
    submission = [submission_line(found.submission)] if found.submission is not None else []
    emit(payload, [*submission, *receipt_lines(items)], json_mode=args.json)
    return 0


def _got(args: argparse.Namespace, item: Attachment, runtime: Runtime, line: str) -> None:
    payload = ok_payload(
        {
            "attachment": attachment_json(item, attachments_dir(runtime.env)),
            "out": None if args.out is None else os.path.abspath(args.out),
        }
    )
    emit(payload, [line], json_mode=args.json)


def _private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def attachment(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        found = attachment_of(conn, args.attachment_id)
        if found is None:
            raise CallboardError(f"no attachment {args.attachment_id}", code="attachment_not_found")
        item, message_id = found
        require_message(conn, message_id, caller.handle)
    stored = attachments_dir(runtime.env) / item.sha256
    if not stored.is_file():
        raise CallboardError(
            f"attachment {item.id} is missing its file {stored}", code="attachment_missing"
        )
    if args.out is None:
        _got(args, item, runtime, str(stored))
        return 0
    if os.path.isdir(args.out):
        raise CallboardError(f"--out: {args.out} is a directory; name a file", code="usage")
    created = False
    try:
        with stored.open("rb") as source, open(args.out, "xb", opener=_private) as target:
            created = True
            shutil.copyfileobj(source, target)
    except FileExistsError as error:
        raise CallboardError(f"--out: {args.out} already exists", code="usage") from error
    except OSError as error:
        if created:
            Path(args.out).unlink(missing_ok=True)
        raise CallboardError(
            f"--out: cannot write {args.out}: {error.strerror}", code="usage"
        ) from error
    _got(args, item, runtime, args.out)
    return 0
