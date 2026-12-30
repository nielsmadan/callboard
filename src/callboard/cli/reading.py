import argparse
import errno
import os
import shlex
import signal
import sqlite3
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from io import FileIO
from pathlib import Path
from typing import BinaryIO, Literal, NamedTuple

from callboard.attachments import CHUNK_BYTES, attachments_of
from callboard.attachments import attachment as attachment_of
from callboard.bellhop_client import Caller
from callboard.cli.context import as_caller, bellhop, session_route, settings, settle_read
from callboard.cli.invitations import invitation_receipts, read_invitation
from callboard.cli.presentation import diagnostic, emit
from callboard.cli.rendering import (
    attachment_json,
    attention_json,
    attention_line,
    attention_settings_lines,
    away_json,
    away_reminder,
    effective_attention,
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
    thread_unread_json,
    thread_unread_line,
)
from callboard.conversations import (
    attention_of,
    attention_settings,
    canonical_id,
    conversation,
    list_conversations,
    require_member,
    require_participants,
    set_attention,
    set_dm_attention,
)
from callboard.errors import CallboardError
from callboard.jsonout import ok_payload
from callboard.messages import (
    follow_thread,
    read_conversation,
    read_message,
    read_thread,
    require_message,
    search_messages,
    seq_of,
    thread_summaries,
)
from callboard.messages import history as history_of
from callboard.models import (
    DEFAULT_ATTENTION,
    SCREENING_SUBJECT_WARNING,
    SCREENING_WARNING,
    Attachment,
    Attention,
    Conversation,
    Message,
    MessageFilter,
    Runtime,
    SearchQuery,
    ThreadSummary,
    attention_level,
)
from callboard.paths import attachments_dir
from callboard.ping import confirm_deleted, refresh, ring_notices
from callboard.receipts import inbox as inbox_of
from callboard.receipts import receipts as receipts_of
from callboard.refs import INVITATION_ID, MESSAGE_ID, ConversationRef, dm_id, parse_ref, ref_of
from callboard.store import away_of, read_transaction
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
    now = runtime.clock()
    with as_caller(args, runtime, bell) as (conn, caller):
        warnings = _refresh(conn, "recipient", caller.handle, bell, now)
        with read_transaction(conn):
            entries = inbox_of(conn, caller.handle)
            away = away_of(conn, [caller.handle], now).get(caller.handle)
    me = caller.handle
    payload = ok_payload(
        {"conversations": [inbox_json(entry, me) for entry in entries], "away": away_json(away)},
        warnings,
    )
    reminder = [away_reminder(away)] if away else []
    emit(payload, [*reminder, *inbox_lines(entries, me)], json_mode=args.json)
    return 0


def conversations(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller), read_transaction(conn):
        found = list_conversations(conn, caller.handle, include_archived=args.include_archived)
        explicit = {item.id: level for item, level in attention_settings(conn, caller.handle)}
    me = caller.handle
    payload = ok_payload(
        {
            "conversations": [
                listed_json(item, me, effective_attention(item, explicit)) for item in found
            ]
        }
    )
    emit(payload, listed_lines(found, me), json_mode=args.json)
    return 0


def _check_search(args: argparse.Namespace) -> None:
    if args.query is not None and not args.query.strip():
        raise CallboardError("empty search; pass the text to find", code="usage")


def _bound(
    conn: sqlite3.Connection, flag: str, message_id: str, caller: str, within: str | None
) -> int:
    found = seq_of(conn, message_id)
    if found is None:
        raise CallboardError(f"{flag}: no message {message_id}", code="message_not_found")
    seq, conversation_id = found
    require_message(conn, message_id, caller)
    if (
        within is not None
        and within != conversation_id
        and canonical_id(conn, within) != conversation_id
    ):
        raise CallboardError(
            f"{flag}: {message_id} is in another conversation ({conversation_id})", code="usage"
        )
    return seq


def _filters(
    conn: sqlite3.Connection, args: argparse.Namespace, caller: str, within: str | None
) -> MessageFilter:
    before: str | None = args.before
    by_message = before is not None and MESSAGE_ID.fullmatch(before) is not None
    if args.since is not None and before is not None and not by_message and args.since >= before:
        raise CallboardError(
            f"--since {args.since} must be earlier than --before {before}", code="usage"
        )
    return MessageFilter(
        since=args.since,
        before_day=None if by_message else before,
        before_seq=(
            _bound(conn, "--before", before, caller, within)
            if before is not None and by_message
            else None
        ),
        after_seq=(
            None if args.after is None else _bound(conn, "--after", args.after, caller, within)
        ),
        sender=args.sender,
        mentions=args.mentions,
        replies_to=args.replies_to,
    )


def _more_hint(args: argparse.Namespace, oldest: str, newest: str) -> str:
    paging_forward = args.after is not None
    query: str | None = getattr(args, "query", None)
    flags: list[str] = []
    for flag, value in (
        ("--in", getattr(args, "scope", None)),
        ("--since", args.since),
        ("--from", args.sender),
        ("--mentions", args.mentions),
        ("--replies-to", args.replies_to),
    ):
        if value is not None:
            flags.extend((flag, value))
    flags.extend(
        flag
        for flag in ("--has-attachment", "--include-archived")
        if getattr(args, flag[2:].replace("-", "_"), False)
    )
    flags.extend(("--limit", str(args.limit)))
    if paging_forward:
        if args.before is not None:
            flags.extend(("--before", args.before))
        flags.extend(("--after", newest))
    else:
        flags.extend(("--before", oldest))
    head = [args.command, *([args.ref] if args.command == "history" else [])]
    if query is None:
        tail: list[str] = []
    elif query.startswith("-"):
        tail = ["--", query]
    else:
        head.append(query)
        tail = []
    label = "newer" if paging_forward else "older"
    caller = [] if args.as_handle is None else ["--as", args.as_handle]
    return f"{label} messages: {shlex.join(['callboard', *caller, *head, *flags, *tail])}"


def _conversation_ref(text: str, caller: str, prefix: str = "") -> ConversationRef:
    try:
        ref = parse_ref(text, caller)
    except CallboardError:
        ref = None
    if not isinstance(ref, ConversationRef):
        raise CallboardError(
            f"{prefix}'{text}' is not a conversation; use @handle, group:<name> or mail:<id>",
            code="usage",
        )
    return ref


def _scope(conn: sqlite3.Connection, text: str, caller: str) -> str:
    return canonical_id(conn, _conversation_ref(text, caller, "--in: ").conversation_id)


def search(args: argparse.Namespace, runtime: Runtime) -> int:
    _check_search(args)
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller), read_transaction(conn):
        query = SearchQuery(
            text=args.query,
            filters=_filters(conn, args, caller.handle, None),
            conversation_id=(
                None if args.scope is None else _scope(conn, args.scope, caller.handle)
            ),
            has_attachment=args.has_attachment,
            include_archived=args.include_archived,
            limit=args.limit,
        )
        hits, more = search_messages(conn, caller.handle, query)
    me = caller.handle
    ids = [hit.message.message.id for hit in hits]
    footer = [_more_hint(args, ids[-1], ids[0])] if more else []
    if args.json:
        found = [search_json(hit, me, needle=args.query) for hit in hits]
        emit(ok_payload({"matches": found, "more": more}), [], json_mode=True)
    else:
        emit({}, [*search_lines(hits, me, needle=args.query), *footer], json_mode=False)
    return 0


@dataclass(frozen=True)
class Listing:
    items: Sequence[Message]
    files: Mapping[str, Sequence[Attachment]]
    fields: Mapping[str, object] = field(default_factory=dict)
    footer: Sequence[str] = ()
    threads: Mapping[str, ThreadSummary] = field(default_factory=dict)


def _show_messages(
    args: argparse.Namespace,
    conversation: Conversation,
    caller: str,
    listing: Listing,
    directory: Path,
) -> int:
    label = ref_of(conversation.id, caller)
    items, files = listing.items, listing.files
    fields: dict[str, object] = {"ref": label, **listing.fields}
    if args.command in ("read", "thread"):
        fields["peek"] = args.peek
    warnings: list[str] = []
    lines: list[str] = []
    if conversation.subject_flagged and conversation.subject is not None:
        fields.update(subject_flagged=True, subject=conversation.subject)
        warnings.append(SCREENING_SUBJECT_WARNING)
        lines.extend((SCREENING_SUBJECT_WARNING, f"subject: {one_line(conversation.subject)}"))
        if args.json:
            diagnostic(SCREENING_SUBJECT_WARNING)
    if args.json:
        fields["messages"] = messages_json(items, files, directory, listing.threads)
        emit(ok_payload(fields, warnings), [], json_mode=True)
        return 0
    empty = "no unread messages" if args.command == "read" else "no messages"
    shown = messages_lines(items, files, directory, listing.threads)
    lines.extend(shown or [f"{empty} in {label}"])
    lines.extend(listing.footer)
    emit({}, lines, json_mode=False)
    return 0


def read(args: argparse.Namespace, runtime: Runtime) -> int:
    if INVITATION_ID.fullmatch(args.ref):
        return read_invitation(args, runtime)
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        ref = parse_ref(args.ref, caller.handle)
        now = runtime.clock()
        whole = isinstance(ref, ConversationRef)
        holder = session_route(args, runtime, caller)
        if isinstance(ref, ConversationRef):
            conversation, items, waiting_rings = read_conversation(
                conn,
                ref.conversation_id,
                caller.handle,
                now,
                peek=args.peek,
                holder_route=holder,
            )
        else:
            conversation, found, waiting_rings = read_message(
                conn,
                ref.message_id,
                caller.handle,
                now,
                peek=args.peek,
                holder_route=holder,
            )
            items = [found]
        with read_transaction(conn):
            unread = (
                [
                    (entry, entry.thread)
                    for entry in inbox_of(conn, caller.handle, conversation_id=conversation.id)
                    if entry.thread is not None
                ]
                if whole
                else []
            )
            files = attachments_of(conn, [item.id for item in items])
            threads = thread_summaries(conn, [item.id for item in items], caller.handle)
        fields = (
            {"threads": [thread_unread_json(entry, thread) for entry, thread in unread]}
            if whole
            else {}
        )
        footer = [thread_unread_line(entry, thread) for entry, thread in unread]
        listing = Listing(items, files, fields, footer, threads)
        directory = attachments_dir(runtime.env)
        code = _show_messages(args, conversation, caller.handle, listing, directory)
        settle_read(conn, waiting_rings, bell, runtime, clear_holder=holder is None)
    return code


def history(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller), read_transaction(conn):
        ref = parse_ref(args.ref, caller.handle)
        if isinstance(ref, ConversationRef):
            shown = ref.conversation_id
            anchor = None
        else:
            where, found = require_message(conn, ref.message_id, caller.handle)
            shown, anchor = where.id, found.id
        filters = _filters(conn, args, caller.handle, shown)
        conversation, items, more = history_of(
            conn, shown, args.limit, caller.handle, filters, anchor=anchor
        )
        files = attachments_of(conn, [item.id for item in items])
        threads = thread_summaries(conn, [item.id for item in items], caller.handle)
    footer = [_more_hint(args, items[0].id, items[-1].id)] if more else []
    listing = Listing(items, files, {"more": more}, footer, threads)
    return _show_messages(args, conversation, caller.handle, listing, attachments_dir(runtime.env))


def thread(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        if args.follow or args.unfollow:
            follow_thread(conn, args.message_id, caller.handle, follows=args.follow)
        holder = session_route(args, runtime, caller)
        view = read_thread(
            conn,
            args.message_id,
            caller.handle,
            runtime.clock(),
            peek=args.peek,
            holder_route=holder,
        )
        with read_transaction(conn):
            files = attachments_of(conn, [item.id for item in view.messages])
        root = view.root
        fields: dict[str, object] = {"root": root}
        state: list[str] = []
        if view.following is not None:
            fields["following"] = view.following
            state.append(
                f"following thread {root}"
                if view.following
                else f"not following thread {root}; run: callboard thread {root} --follow"
            )
        listing = Listing(view.messages, files, fields, state)
        directory = attachments_dir(runtime.env)
        code = _show_messages(args, view.conversation, caller.handle, listing, directory)
        settle_read(conn, view.waiting_rings, bell, runtime, clear_holder=holder is None)
    return code


def receipts(args: argparse.Namespace, runtime: Runtime) -> int:
    if INVITATION_ID.fullmatch(args.message_id):
        return invitation_receipts(args, runtime)
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        _, found = require_message(conn, args.message_id, caller.handle)
        warnings = list(
            dict.fromkeys(
                [
                    *refresh(conn, "message", found.id, bell, runtime.clock()),
                    *confirm_deleted(conn, bell, runtime.clock(), found.id),
                ]
            )
        )
        for warning in warnings:
            diagnostic(warning)
        ring_notices(conn, bell, runtime.clock(), found.id)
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


@contextmanager
def _reading_stored(item: Attachment, stored: Path) -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise CallboardError(
            f"attachment {item.id}: cannot read its file {stored}: {error.strerror or error}",
            code="attachment_missing",
        ) from error


def _stored_file_exists(item: Attachment, stored: Path) -> bool:
    with _reading_stored(item, stored):
        try:
            return stat.S_ISREG(stored.stat().st_mode)
        except FileNotFoundError:
            return False


def _discard_partial(out: str, identity: os.stat_result) -> None:
    try:
        if os.path.samestat(identity, os.lstat(out)):
            os.unlink(out)
    except FileNotFoundError:
        pass
    except OSError as error:
        diagnostic(f"--out: cannot remove partial copy {out}: {error.strerror or error}")


def _write_all(target: FileIO, chunk: bytes) -> None:
    remaining = memoryview(chunk)
    while remaining:
        written = target.write(remaining)
        if not written:
            raise OSError(errno.EIO, "no bytes were written")
        remaining = remaining[written:]


def _copy_chunks(item: Attachment, stored: Path, source: BinaryIO, target: FileIO) -> None:
    while True:
        with _reading_stored(item, stored):
            chunk = source.read(CHUNK_BYTES)
        if not chunk:
            return
        _write_all(target, chunk)


def _copy_stored(item: Attachment, stored: Path, source: BinaryIO, out: str) -> None:
    caller_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    try:
        # An interrupt between creating the file and arming its cleanup waits until both are done.
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        # `created` stays open through cleanup, so a replacement cannot reuse its inode.
        with open(out, "xb", buffering=0, opener=_private) as created:
            identity = os.fstat(created.fileno())
            try:
                signal.pthread_sigmask(signal.SIG_SETMASK, caller_mask)
                # Unbuffered, so closing cannot replace an earlier error or interrupt.
                with open(os.dup(created.fileno()), "wb", buffering=0) as target:
                    _copy_chunks(item, stored, source, target)
            except BaseException:
                try:
                    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
                finally:
                    _discard_partial(out, identity)
                raise
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, caller_mask)


def attachment(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        found = attachment_of(conn, args.attachment_id)
        if found is None:
            raise CallboardError(f"no attachment {args.attachment_id}", code="attachment_not_found")
        item, message_id = found
        require_message(conn, message_id, caller.handle)
    stored = attachments_dir(runtime.env) / item.sha256
    if not _stored_file_exists(item, stored):
        raise CallboardError(
            f"attachment {item.id} is missing its file {stored}", code="attachment_missing"
        )
    if args.out is None:
        _got(args, item, runtime, str(stored))
        return 0
    if os.path.isdir(args.out):
        raise CallboardError(f"--out: {args.out} is a directory; name a file", code="usage")
    with _reading_stored(item, stored):
        source = stored.open("rb")
    try:
        with source:
            _copy_stored(item, stored, source, args.out)
    except FileExistsError as error:
        raise CallboardError(f"--out: {args.out} already exists", code="usage") from error
    except OSError as error:
        raise CallboardError(
            f"--out: cannot write {args.out}: {error.strerror or error}", code="usage"
        ) from error
    _got(args, item, runtime, args.out)
    return 0


def _attention_ref(text: str, caller: str) -> tuple[str, str | None]:
    shown = _conversation_ref(text, caller).conversation_id
    if shown == dm_id(caller, caller):
        raise CallboardError("there is no direct chat with yourself", code="usage")
    partner = ref_of(shown, caller).removeprefix("@") if shown.startswith("dm:") else None
    return shown, partner


class AttentionView(NamedTuple):
    conversation: Conversation
    level: Attention
    is_default: bool


def _set_attention(
    conn: sqlite3.Connection,
    shown: str,
    partner: str | None,
    caller: str,
    level: Attention,
    now: str,
) -> AttentionView:
    if partner is None:
        found = set_attention(conn, shown, caller, level)
    else:
        found = set_dm_attention(conn, caller, partner, level, now)
    return AttentionView(found, level, level == DEFAULT_ATTENTION[found.kind])


def _show_attention(
    conn: sqlite3.Connection, shown: str, partner: str | None, caller: str, now: str
) -> AttentionView:
    with read_transaction(conn):
        if partner is not None:
            require_participants(conn, [partner])
        if partner is not None and conversation(conn, shown) is None:
            unstarted = Conversation(shown, "dm", None, None, None, caller, now)
            return AttentionView(unstarted, attention_level("dm", None), True)
        found = require_member(conn, canonical_id(conn, shown), caller, shown)
        level = attention_of(conn, found.id, [caller])[caller]
    return AttentionView(found, attention_level(found.kind, level), level is None)


def attention(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        me = caller.handle
        if args.ref is None:
            with read_transaction(conn):
                found = attention_settings(conn, me)
            payload = ok_payload(
                {"settings": [attention_json(item, me, level) for item, level in found]}
            )
            emit(payload, attention_settings_lines(found, me), json_mode=args.json)
            return 0
        shown, partner = _attention_ref(args.ref, me)
        view = (
            _show_attention(conn, shown, partner, me, runtime.clock())
            if args.level is None
            else _set_attention(conn, shown, partner, me, args.level, runtime.clock())
        )
    payload = ok_payload(
        {**attention_json(view.conversation, me, view.level), "default": view.is_default}
    )
    line = attention_line(view.conversation, me, view.level, default=view.is_default)
    emit(payload, [line], json_mode=args.json)
    return 0
