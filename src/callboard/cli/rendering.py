from collections.abc import Mapping, Sequence
from pathlib import Path

from callboard.deletion import TOMBSTONE
from callboard.models import (
    ADMIN_BODY_LIMIT,
    SCREENING_SUBJECT_WARNING,
    SCREENING_WARNING,
    Attachment,
    Attention,
    AuditEvent,
    Away,
    Conversation,
    ConversationSummary,
    Delivery,
    GroupInfo,
    GroupOpenness,
    InboxEntry,
    ListedGroup,
    Message,
    MessageStatus,
    MessageUpdate,
    Receipt,
    SearchHit,
    Sequenced,
    Snapshot,
    ThreadRef,
    ThreadSummary,
    attention_level,
)
from callboard.refs import ref_of
from callboard.text import THREAD_SUBJECT_LIMIT, one_line, quoted, shortened, visible

PREVIEW_LIMIT = 140
LISTED_TEXT_LIMIT = 60
MATCH_CONTEXT = 30


def away_json(away: Away | None) -> dict[str, object] | None:
    if away is None:
        return None
    return {
        "handle": away.handle,
        "note": away.note,
        "ends_at": away.ends_at,
        "started_at": away.started_at,
    }


def away_status(away: Away, note_limit: int | None = None) -> str:
    until = f" until {away.ends_at}" if away.ends_at else ""
    if not away.note:
        return f"away{until}"
    note = one_line(away.note) if note_limit is None else shortened(away.note, note_limit)
    return f"away{until}: {note}"


def away_reminder(away: Away) -> str:
    return f"you are {away_status(away)}; when you are back, run: callboard back"


def away_notice(away: Away, *, mailed: bool) -> str:
    handle = f"@{away.handle}"
    advice = f"{handle} reads your mail" if mailed else f"send mail if needed: {handle} reads it"
    return f"{handle} is {away_status(away)}; {advice} on return"


def conversation_count(entries: Sequence[InboxEntry]) -> int:
    return len({entry.conversation.id for entry in entries})


def unread_summary(entries: Sequence[InboxEntry]) -> str:
    unread = sum(entry.unread for entry in entries)
    if not unread:
        return "nothing unread"
    count = conversation_count(entries)
    noun = "conversation" if count == 1 else "conversations"
    return f"{unread} unread in {count} {noun}; run: callboard inbox"


def attachment_json(item: Attachment, directory: Path) -> dict[str, object]:
    return {
        "id": item.id,
        "filename": item.filename,
        "media_type": item.media_type,
        "size": item.size,
        "path": str(directory / item.sha256),
    }


def delivery_json(delivery: Delivery | None) -> dict[str, object] | None:
    return None if delivery is None else {"state": delivery.state, "error": delivery.error}


def message_json(
    item: Message,
    files: Sequence[Attachment],
    directory: Path,
    summary: ThreadSummary | None = None,
) -> dict[str, object]:
    payload = _message_fields(item, files, directory)
    if item.thread_id is not None:
        payload["thread_id"] = item.thread_id
    if summary is not None:
        payload["replies"] = replies_json(summary)
    return payload


def _message_fields(
    item: Message, files: Sequence[Attachment], directory: Path
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": item.id,
        "conversation_id": item.conversation_id,
        "sender": item.sender,
        **({"flagged": True} if item.flagged else {}),
        **({"deleted": True} if item.deleted else {}),
        "body": item.body,
        "parent_id": item.parent_id,
        "created_at": item.created_at,
        "attachments": [attachment_json(file, directory) for file in files],
    }
    if item.group_position is not None:
        payload["group_position"] = item.group_position
    if item.submission is not None:
        payload["submission"] = delivery_json(item.submission)
    return payload


def attachment_line(item: Attachment, directory: Path) -> str:
    return (
        f"  attachment {item.id}  {one_line(item.filename)}  {item.media_type}  {item.size} bytes"
        f"  {directory / item.sha256}"
    )


def replies_json(summary: ThreadSummary) -> dict[str, object]:
    return {
        "count": summary.count,
        "latest_at": summary.latest_at,
        "latest_sender": summary.latest_sender,
    }


def _thread_tail(summary: ThreadSummary | None) -> str:
    if summary is None:
        return ""
    noun = "reply" if summary.count == 1 else "replies"
    return f" [thread: {summary.count} {noun}, latest {summary.latest_sender} {summary.latest_at}]"


def _deleted_tag(item: Message) -> str:
    return f" {TOMBSTONE}" if item.deleted else ""


def _deleted_body(item: Message) -> str:
    prefix = f"{TOMBSTONE}\n"
    if item.deleted and item.body.startswith(prefix):
        return item.body.removeprefix(prefix)
    return item.body


def message_lines(
    item: Message,
    files: Sequence[Attachment],
    directory: Path,
    summary: ThreadSummary | None = None,
) -> list[str]:
    reply = f" (reply to {item.parent_id})" if item.parent_id else ""
    body = visible(_deleted_body(item)).split("\n")
    if item.flagged:
        body.insert(0, SCREENING_WARNING)
    first, *rest = body
    status = f" [{submission_line(item.submission)}]" if item.submission is not None else ""
    tail = _thread_tail(summary)
    deleted = _deleted_tag(item)
    return [
        f"{item.id}  {item.created_at}  {item.sender}{reply}{status}{tail}{deleted}: {first}",
        *(f"  {line}" for line in rest),
        *(attachment_line(file, directory) for file in files),
    ]


def messages_json(
    items: Sequence[Message],
    files: Mapping[str, Sequence[Attachment]],
    directory: Path,
    threads: Mapping[str, ThreadSummary],
) -> list[dict[str, object]]:
    return [
        message_json(item, files.get(item.id, ()), directory, threads.get(item.id))
        for item in items
    ]


def messages_lines(
    items: Sequence[Message],
    files: Mapping[str, Sequence[Attachment]],
    directory: Path,
    threads: Mapping[str, ThreadSummary],
) -> list[str]:
    return [
        line
        for item in items
        for line in message_lines(item, files.get(item.id, ()), directory, threads.get(item.id))
    ]


def conversation_json(found: Conversation, caller: str) -> dict[str, object]:
    return {
        "ref": ref_of(found.id, caller),
        "id": found.id,
        "kind": found.kind,
        "name": found.name,
        **_subject_fields(found),
        "project": found.project,
    }


def inbox_json(entry: InboxEntry, caller: str) -> dict[str, object]:
    return {
        **conversation_json(entry.conversation, caller),
        "unread": entry.unread,
        "mentions": entry.mentions,
        "sender": entry.sender,
        **({"flagged_unread": entry.flagged_unread} if entry.flagged_unread else {}),
        **({"thread": thread_ref_json(entry.thread)} if entry.thread is not None else {}),
    }


def thread_ref_json(thread: ThreadRef) -> dict[str, object]:
    flag = {"subject_flagged": True} if thread.subject_flagged else {}
    deleted = {"deleted": True} if thread.root_deleted else {}
    return {"root": thread.root, "subject": thread.subject, **flag, **deleted}


def thread_unread_json(entry: InboxEntry, thread: ThreadRef) -> dict[str, object]:
    return {
        **thread_ref_json(thread),
        "unread": entry.unread,
        "mentions": entry.mentions,
        **({"flagged_unread": entry.flagged_unread} if entry.flagged_unread else {}),
    }


def _thread_hint(thread: ThreadRef | None) -> str:
    if thread is None:
        return ""
    if thread.root_deleted:
        return f" in thread {thread.root} {TOMBSTONE}"
    subject = "" if thread.subject is None else f" {quoted(thread.subject, THREAD_SUBJECT_LIMIT)}"
    return f" in thread {thread.root}{subject}"


def _unread_counts(entry: InboxEntry) -> str:
    mentions = entry.mentions
    tail = f", {mentions} mention{'s' if mentions > 1 else ''}" if mentions else ""
    return f"{entry.unread} unread{tail}"


def thread_unread_line(entry: InboxEntry, thread: ThreadRef) -> str:
    return (
        f"{_unread_counts(entry)}{_thread_hint(thread)}{_flagged_unread(entry)};"
        f" run: callboard thread {thread.root}"
    )


def inbox_line(entry: InboxEntry, caller: str, width: int) -> str:
    return (
        f"{ref_of(entry.conversation.id, caller):<{width}}  {_unread_counts(entry)}"
        f"{_thread_hint(entry.thread)}{_flagged_unread(entry)}"
    )


def _flagged_unread(entry: InboxEntry) -> str:
    return f", {entry.flagged_unread} flagged by screening" if entry.flagged_unread else ""


def mail_line(entry: InboxEntry, width: int) -> str:
    subject = _shown_subject(entry.conversation)
    return (
        f"{entry.conversation.id:<{width}}  {entry.unread} unread{_flagged_unread(entry)}"
        f"  from {entry.sender}: {subject}"
    )


def inbox_lines(entries: Sequence[InboxEntry], caller: str) -> list[str]:
    chats = [entry for entry in entries if entry.conversation.kind != "mail"]
    mail = [entry for entry in entries if entry.conversation.kind == "mail"]
    if not entries:
        return ["no unread messages"]
    chat_width = max((len(ref_of(entry.conversation.id, caller)) for entry in chats), default=0)
    mail_width = max((len(entry.conversation.id) for entry in mail), default=0)
    chat_lines = [inbox_line(entry, caller, chat_width) for entry in chats]
    mail_lines = ["mail:", *(f"  {mail_line(entry, mail_width)}" for entry in mail)] if mail else []
    return [*chat_lines, *([""] if chat_lines and mail_lines else []), *mail_lines]


def receipt_json(receipt: Receipt) -> dict[str, object]:
    payload: dict[str, object] = {
        "recipient": receipt.recipient,
        "ping": receipt.ping,
        "ping_state": receipt.ping_state,
        "bellhop_id": receipt.bellhop_id,
        "inline": receipt.inline,
        "read_at": receipt.read_at,
    }
    if receipt.delivery is not None:
        payload["delivery"] = delivery_json(receipt.delivery)
    return payload


def _delivery_line(receipt: Receipt) -> str:
    delivery = receipt.delivery
    if delivery is None:
        return "-"
    return delivery.state if delivery.error is None else f"{delivery.state} ({delivery.error})"


def submission_line(delivery: Delivery) -> str:
    state = delivery.state if delivery.error is None else f"{delivery.state} ({delivery.error})"
    return f"home {state}"


def receipt_lines(items: Sequence[Receipt]) -> list[str]:
    headers = ("recipient", "ping", "state", "read")
    rows: list[tuple[str, ...]] = [
        (item.recipient, item.ping, item.ping_state or "-", item.read_at or "-") for item in items
    ]
    if any(item.delivery is not None for item in items):
        return receipt_table(
            (*headers, "delivery"),
            [(*row, _delivery_line(item)) for row, item in zip(rows, items, strict=True)],
        )
    return receipt_table(headers, rows)


def receipt_table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> list[str]:
    table = [headers, *rows]
    widths = [max(map(len, column)) for column in zip(*table, strict=True)][:-1]
    return [
        "  ".join(
            [*(cell.ljust(width) for cell, width in zip(row[:-1], widths, strict=True)), row[-1]]
        )
        for row in table
    ]


def last_json(item: Sequenced) -> dict[str, object]:
    payload: dict[str, object] = {
        "seq": item.seq,
        "id": item.message.id,
        "sender": item.message.sender,
        "created_at": item.message.created_at,
        "preview": _preview(item.message),
        **({"flagged": True} if item.message.flagged else {}),
        **({"deleted": True} if item.message.deleted else {}),
        **_status_json(item.status),
    }
    if item.message.submission is not None:
        payload["submission"] = delivery_json(item.message.submission)
    return payload


def _status_json(status: MessageStatus) -> dict[str, object]:
    payload: dict[str, object] = {}
    if status.revision is not None:
        payload["status_revision"] = status.revision
    if status.deliveries:
        payload["deliveries"] = [
            {"recipient": item.recipient, "delivery": delivery_json(item.delivery)}
            for item in status.deliveries
        ]
    if status.deliveries_truncated:
        payload["deliveries_truncated"] = True
    return payload


def message_update_json(item: MessageUpdate) -> dict[str, object]:
    return {
        "id": item.id,
        "conversation_id": item.conversation_id,
        "seq": item.seq,
        "parent_id": item.parent_id,
        "group_position": item.group_position,
        "submission": delivery_json(item.submission),
        **_status_json(item.status),
        **({} if item.tombstone is None else {"deleted": True, "body": item.tombstone}),
    }


def _preview(item: Message, *, body: str | None = None) -> str:
    if item.flagged:
        return SCREENING_WARNING
    return shortened(item.body if body is None else body, PREVIEW_LIMIT)


def _subject_fields(found: Conversation) -> dict[str, object]:
    if found.subject_flagged:
        return {"subject": None, "subject_flagged": True}
    return {"subject": found.subject}


def _openness_fields(found: GroupOpenness | None) -> dict[str, object]:
    return {} if found is None else {"open": found.local, "remote_open": found.remote}


def summary_json(summary: ConversationSummary) -> dict[str, object]:
    found = summary.conversation
    return {
        "id": found.id,
        "kind": found.kind,
        "name": found.name,
        **_subject_fields(found),
        "description": found.description,
        "project": found.project,
        "archived": found.archived,
        **_openness_fields(summary.openness),
        "created_by": found.created_by,
        "created_at": found.created_at,
        "members": list(summary.members),
        "aliases": list(summary.aliases),
        "messages": summary.messages,
        "first_seq": summary.first_seq,
        "last": None if summary.last is None else last_json(summary.last),
    }


def admin_message_json(
    item: Sequenced, files: Sequence[Attachment], directory: Path
) -> dict[str, object]:
    message = item.message
    return {
        "seq": item.seq,
        **_message_fields(message, files, directory),
        **_status_json(item.status),
        "body": message.body[:ADMIN_BODY_LIMIT],
        "body_truncated": len(message.body) > ADMIN_BODY_LIMIT,
    }


def admin_messages_json(
    items: Sequence[Sequenced], files: Mapping[str, Sequence[Attachment]], directory: Path
) -> list[dict[str, object]]:
    return [admin_message_json(item, files.get(item.message.id, ()), directory) for item in items]


def message_count(summary: ConversationSummary) -> str:
    return f"{summary.messages} message{'' if summary.messages == 1 else 's'}"


def _archived_label(label: str, found: Conversation) -> str:
    return f"{label} (archived)" if found.archived else label


def summary_label(summary: ConversationSummary) -> str:
    return _archived_label(summary.conversation.id, summary.conversation)


def summary_line(summary: ConversationSummary, widths: tuple[int, int]) -> str:
    head = f"{summary_label(summary):<{widths[0]}}  {message_count(summary):<{widths[1]}}"
    last = summary.last
    if last is None:
        return head.rstrip()
    message = last.message
    preview = _preview(message, body=_deleted_body(message))
    return f"{head}  {message.created_at} {message.sender}{_deleted_tag(message)}: {preview}"


def summary_lines(summaries: Sequence[ConversationSummary]) -> list[str]:
    widths = (
        max((len(summary_label(summary)) for summary in summaries), default=0),
        max((len(message_count(summary)) for summary in summaries), default=0),
    )
    return [summary_line(summary, widths) for summary in summaries] or ["no conversations"]


def admin_message_lines(item: Sequenced, files: Sequence[Attachment], directory: Path) -> list[str]:
    first, *rest = message_lines(item.message, files, directory)
    return [f"#{item.seq}  {first}", *rest]


def admin_messages_lines(
    items: Sequence[Sequenced], files: Mapping[str, Sequence[Attachment]], directory: Path
) -> list[str]:
    return [
        line
        for item in items
        for line in admin_message_lines(item, files.get(item.message.id, ()), directory)
    ]


def watch_snapshot_line(store: Path, found: Snapshot) -> str:
    count = len(found.conversations)
    noun = "conversation" if count == 1 else "conversations"
    return f"watching {store}: {count} {noun}, cursor {found.cursor}"


def watch_message_line(item: Sequenced) -> str:
    message = item.message
    head = f"#{item.seq}  {message.conversation_id}  {message.sender}{_deleted_tag(message)}"
    if message.flagged:
        return f"{head}  {message.id}  {SCREENING_WARNING}"
    first = visible(_deleted_body(message)).split("\n")[0]
    return f"{head}: {first}"


def audit_json(event: AuditEvent) -> dict[str, object]:
    outcome = event.outcome
    return {
        "attempt_id": event.attempt_id,
        "message_id": event.attempt_id if outcome.action == "flag" else None,
        "conversation_id": event.conversation_id,
        "sender": event.sender,
        "recipients": list(event.recipients),
        "created_at": event.created_at,
        "action": outcome.action,
        "model": outcome.model,
        "score": outcome.score,
        "category": outcome.category,
        "error_code": outcome.error_code,
    }


def audit_line(event: AuditEvent) -> str:
    data = audit_json(event)
    details = "".join(
        f"  {name}={data[name]}"
        for name in ("model", "score", "category", "error_code")
        if data[name] is not None
    )
    recipients = f" [{', '.join(event.recipients)}]" if event.recipients else ""
    return (
        f"{event.created_at}  {event.outcome.action}  {event.attempt_id}"
        f"  {event.sender} -> {event.conversation_id}{recipients}{details}"
    )


def listed_json(found: Conversation, caller: str, attention: Attention | None) -> dict[str, object]:
    return {
        **conversation_json(found, caller),
        "description": found.description,
        "archived": found.archived,
        "attention": attention,
    }


def listed_group_json(
    listed: ListedGroup, caller: str, attention: Attention | None
) -> dict[str, object]:
    return {
        **listed_json(listed.conversation, caller, attention),
        "open": listed.open,
        "joined": listed.joined,
    }


def effective_attention(found: Conversation, explicit: Mapping[str, Attention]) -> Attention:
    return attention_level(found.kind, explicit.get(found.id))


def attention_json(found: Conversation, caller: str, level: Attention) -> dict[str, object]:
    return {"ref": ref_of(found.id, caller), "conversation_id": found.id, "level": level}


def attention_line(found: Conversation, caller: str, level: Attention, *, default: bool) -> str:
    return f"attention for {ref_of(found.id, caller)}: {level}{' (default)' if default else ''}"


def attention_settings_lines(
    settings: Sequence[tuple[Conversation, Attention]], caller: str
) -> list[str]:
    width = max((len(ref_of(found.id, caller)) for found, _ in settings), default=0)
    return [f"{ref_of(found.id, caller):<{width}}  {level}" for found, level in settings] or [
        "no attention settings; every conversation uses its default"
    ]


def _listed_label(found: Conversation, caller: str) -> str:
    return _archived_label(ref_of(found.id, caller), found)


def _listed_description(found: Conversation) -> str:
    if found.description is None:
        return ""
    return f"  {shortened(found.description, LISTED_TEXT_LIMIT)}"


def listed_group_lines(groups: Sequence[ListedGroup], caller: str) -> list[str]:
    width = max((len(_listed_label(item.conversation, caller)) for item in groups), default=0)
    return [
        "  ".join(
            (
                _listed_label(item.conversation, caller).ljust(width),
                "open" if item.open else "closed",
                "joined" if item.joined else "not joined",
                one_line(item.conversation.project) if item.conversation.project else "-",
            )
        )
        + _listed_description(item.conversation)
        for item in groups
    ] or ["no groups"]


def group_info_json(info: GroupInfo) -> dict[str, object]:
    found = info.conversation
    return {
        "conversation": found.id,
        "name": found.name,
        "description": found.description,
        "project": found.project,
        "open": info.open,
        "joined": info.joined,
        "created_by": found.created_by,
        "created_at": found.created_at,
        "archived": found.archived,
        "members": None if info.members is None else list(info.members),
        "aliases": list(info.aliases),
        "messages": info.messages,
        "attention": info.attention,
    }


def group_info_lines(info: GroupInfo) -> list[str]:
    found = info.conversation
    description = "-" if found.description is None else one_line(found.description)
    members = "join to see" if info.members is None else ", ".join(info.members)
    return [
        f"name: {found.name}",
        f"description: {description}",
        f"project: {one_line(found.project) if found.project else '-'}",
        _archived_label("open" if info.open else "closed", found),
        f"created by {found.created_by} at {found.created_at}",
        f"members: {members}",
        *([f"former names: {', '.join(info.aliases)}"] if info.aliases else []),
        f"messages: {info.messages}",
        *([f"attention: {info.attention}"] if info.attention is not None else []),
    ]


def _shown_subject(found: Conversation) -> str:
    if found.subject_flagged:
        return SCREENING_SUBJECT_WARNING
    return one_line(found.subject) if found.subject is not None else ""


def listed_lines(conversations: Sequence[Conversation], caller: str) -> list[str]:
    width = max((len(_listed_label(found, caller)) for found in conversations), default=0)
    return [
        f"{_listed_label(found, caller).ljust(width)}  {found.kind}  {_shown_subject(found)}".rstrip()
        + _listed_description(found)
        for found in conversations
    ] or ["no conversations"]


def _match_start(text: str, needle: str) -> int:
    folded = [(index, piece) for index, char in enumerate(text) for piece in char.casefold()]
    at = "".join(piece for _, piece in folded).find(needle)
    return folded[at][0] if at >= 0 else 0


def _match_preview(message: Message, needle: str | None, *, body: str | None = None) -> str:
    if message.flagged:
        return SCREENING_WARNING
    shown = message.body if body is None else body
    flat = one_line(shown)
    if len(flat) <= PREVIEW_LIMIT:
        return flat
    found = 0 if needle is None else _match_start(shown, needle.casefold())
    match = len(one_line(shown[:found]))
    start = max(0, min(match - MATCH_CONTEXT, len(flat) - (PREVIEW_LIMIT - 1)))
    lead = "…" if start else ""
    return lead + shortened(flat[start:], PREVIEW_LIMIT - len(lead))


def search_json(hit: SearchHit, caller: str, *, needle: str | None) -> dict[str, object]:
    found = hit.conversation
    message = hit.message.message
    return {
        "message_id": message.id,
        "conversation_id": found.id,
        "ref": ref_of(found.id, caller),
        "sender": message.sender,
        **({"deleted": True} if message.deleted else {}),
        "created_at": message.created_at,
        **_subject_fields(found),
        "preview": _match_preview(message, needle),
        "archived": found.archived,
    }


def _search_line(hit: SearchHit, caller: str, *, needle: str | None) -> str:
    found = hit.conversation
    message = hit.message.message
    label = _listed_label(found, caller)
    subject = _shown_subject(found)
    where = f"{label} ({subject})" if subject else label
    preview = _match_preview(message, needle, body=_deleted_body(message))
    return f"{message.id}  {message.created_at}{_deleted_tag(message)}  {where}  {message.sender}: {preview}"


def search_lines(hits: Sequence[SearchHit], caller: str, *, needle: str | None) -> list[str]:
    return [_search_line(hit, caller, needle=needle) for hit in hits] or ["no matches"]
