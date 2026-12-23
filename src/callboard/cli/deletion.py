import argparse
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing

from callboard.cli.context import active_caller, bellhop, draft_of, screen_text, settings
from callboard.cli.presentation import diagnostic, emit
from callboard.config import Config
from callboard.conversations import clean_text
from callboard.deletion import (
    REASON_LIMIT,
    delete_message,
    deletion_recipients,
    find_deletion,
    original_body,
    reason_repeats_message,
    recent_deletions,
    repeats_original,
)
from callboard.errors import CallboardError
from callboard.jsonout import ok_payload
from callboard.models import Deletion, DeletionRecipient, Runtime
from callboard.paths import store_path
from callboard.ping import refresh, ring_notices
from callboard.refs import MESSAGE_ID
from callboard.store import open_readonly, open_store, read_transaction
from callboard.text import one_line

OPERATOR = "(local operator)"
REASON_PROMPT = "reason (do not quote the message or paste secrets): "


def _checked_id(message_id: str) -> str:
    if MESSAGE_ID.fullmatch(message_id) is None:
        raise CallboardError("not a message id; use the exact cb_… id", code="usage")
    return message_id


def _reason(runtime: Runtime) -> str:
    if sys.stdin is not None and sys.stdin.isatty():
        print(REASON_PROMPT, end="", file=sys.stderr, flush=True)
        raw = sys.stdin.readline()
    else:
        try:
            raw = runtime.stdin()
        except UnicodeDecodeError as error:
            raise CallboardError("stdin is not valid UTF-8 text", code="usage") from error
    reason = clean_text(one_line(" ".join(raw.split())), "deletion reason", REASON_LIMIT)
    if reason is None:
        raise CallboardError("a deletion needs a reason; pipe it on stdin", code="usage")
    try:
        reason.encode("utf-8")
    except UnicodeEncodeError as error:
        raise CallboardError("stdin is not valid UTF-8 text", code="usage") from error
    return reason


def _screen_reason(
    conn: sqlite3.Connection,
    message_id: str,
    reason: str,
    who: str,
    config: Config,
    runtime: Runtime,
) -> None:
    if not config.security.enabled:
        raise CallboardError(
            "a deletion reason must be screened and screening is off; run: callboard security setup",
            code="screening_unavailable",
        )
    attempt = draft_of(f"deletion:{message_id}", who, reason, None, runtime)
    screen_text(conn, attempt, [], config, runtime, "deletion reason")


def deletion_json(deletion: Deletion) -> dict[str, object]:
    return {
        "message_id": deletion.message_id,
        "conversation_id": deletion.conversation_id,
        "sender": deletion.sender,
        "deleted_by": deletion.deleted_by,
        "authority": deletion.authority,
        "deleted_at": deletion.deleted_at,
        "reason": deletion.reason,
    }


def _inventory_json(
    deletion: Deletion, recipients: Sequence[DeletionRecipient]
) -> dict[str, object]:
    return {
        "queued_canceled": deletion.queued_canceled,
        "queued_unidentified": deletion.queued_unidentified,
        "peer_locations": list(deletion.peer_locations),
        "peer_locations_complete": deletion.peer_locations_complete,
        "recipients": [
            {
                "recipient": item.recipient,
                "evidence": item.evidence,
                "detail": item.detail,
                "bellhop_copy": item.bellhop_copy,
                "notice": item.notice,
                "notice_detail": item.notice_detail,
                "notice_bellhop_id": item.notice_bellhop_id,
            }
            for item in recipients
        ],
    }


def _summary_line(deletion: Deletion) -> str:
    who = deletion.deleted_by or OPERATOR
    return (
        f"{deletion.message_id} from {deletion.sender} in {deletion.conversation_id}"
        f" deleted by {who} at {deletion.deleted_at}: {deletion.reason}"
    )


def _recipient_line(item: DeletionRecipient) -> str:
    copy = f"; bellhop copy {item.bellhop_copy}" if item.bellhop_copy else ""
    detail = f" ({item.notice_detail})" if item.notice_detail else ""
    notice = f"; notice {item.notice}{detail}" if item.notice else ""
    return f"  {item.recipient}  {item.evidence} ({item.detail}){copy}{notice}"


def _inventory_lines(deletion: Deletion, recipients: Sequence[DeletionRecipient]) -> list[str]:
    peers = ", ".join(deletion.peer_locations) or "none recorded"
    unidentified = (
        f"; {deletion.queued_unidentified} queued payloads could not be identified"
        if deletion.queued_unidentified
        else ""
    )
    return [
        f"queued copies canceled: {deletion.queued_canceled}{unidentified}",
        f"peer locations: {peers}{'' if deletion.peer_locations_complete else ' (incomplete)'}",
        *(_recipient_line(item) for item in recipients),
    ]


def _delete(
    conn: sqlite3.Connection, message_id: str, sender: str | None, config: Config, runtime: Runtime
) -> tuple[Deletion, bool, list[str]]:
    existing = find_deletion(conn, message_id)
    if existing is not None and sender in (None, existing.sender):
        return existing, False, []
    _, _, body = original_body(conn, message_id, sender=sender)
    reason = _reason(runtime)
    if repeats_original(reason, body):
        raise reason_repeats_message()
    _screen_reason(conn, message_id, reason, sender or OPERATOR, config, runtime)
    bell = bellhop(runtime, config)
    warnings = refresh(conn, "message", message_id, bell, runtime.clock())
    deletion, created = delete_message(conn, message_id, reason, runtime.clock(), sender=sender)
    if created:
        warnings += ring_notices(conn, bell, runtime.clock(), message_id)[1]
    return deletion, created, warnings


def delete(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None or runtime.env.get("CALLBOARD_AS"):
        raise CallboardError(
            "delete uses this session's own handle; it takes no --as and no CALLBOARD_AS",
            code="usage",
        )
    message_id = _checked_id(args.message_id)
    config = settings(runtime)
    with closing(open_store(store_path(runtime.env))) as conn:
        caller = active_caller(conn, None, bellhop(runtime, config), runtime.clock())
        deletion, created, issues = _delete(conn, message_id, caller.handle, config, runtime)
    incomplete = (
        f"{message_id} is deleted; some deletion notices or delivery checks did not complete;"
        f" the local operator can run: callboard admin deletion {message_id}"
    )
    warnings = [incomplete] if issues else []
    for warning in warnings:
        diagnostic(warning)
    status = "deleted" if created else "already deleted"
    emit(
        ok_payload({"deletion": deletion_json(deletion), "already_deleted": not created}, warnings),
        [f"{status}: {_summary_line(deletion)}"],
        json_mode=args.json,
    )
    return 0


def admin_delete(args: argparse.Namespace, runtime: Runtime) -> int:
    message_id = _checked_id(args.message_id)
    if not args.acknowledge_operator:
        raise CallboardError(
            "pass --acknowledge-operator to delete another participant's message as the local"
            " operator",
            code="usage",
        )
    config = settings(runtime)
    path = store_path(runtime.env)
    if not path.exists():
        raise CallboardError(f"no message {message_id}", code="message_not_found")
    with closing(open_store(path)) as conn:
        deletion, created, warnings = _delete(conn, message_id, None, config, runtime)
        recipients = deletion_recipients(conn, message_id)
    for warning in warnings:
        diagnostic(warning)
    status = "deleted" if created else "already deleted"
    emit(
        ok_payload(
            {
                "deletion": {**deletion_json(deletion), **_inventory_json(deletion, recipients)},
                "already_deleted": not created,
            },
            warnings,
        ),
        [f"{status}: {_summary_line(deletion)}", *_inventory_lines(deletion, recipients)],
        json_mode=args.json,
    )
    return 0


def _recorded(message_id: str, found: Deletion | None) -> Deletion:
    if found is None:
        raise CallboardError(f"no deletion recorded for {message_id}", code="message_not_found")
    return found


def admin_deletion(args: argparse.Namespace, runtime: Runtime) -> int:
    message_id = None if args.message_id is None else _checked_id(args.message_id)
    conn = open_readonly(store_path(runtime.env))
    if conn is None:
        found: list[Deletion] = []
        recipients: list[DeletionRecipient] = []
        if message_id is not None:
            raise CallboardError(f"no deletion recorded for {message_id}", code="message_not_found")
    else:
        with closing(conn), read_transaction(conn):
            if message_id is None:
                found, recipients = recent_deletions(conn, args.limit), []
            else:
                found = [_recorded(message_id, find_deletion(conn, message_id))]
                recipients = deletion_recipients(conn, message_id)
    if message_id is None:
        emit(
            ok_payload({"deletions": [deletion_json(item) for item in found]}),
            [_summary_line(item) for item in found] or ["no deletions"],
            json_mode=args.json,
        )
        return 0
    deletion = found[0]
    emit(
        ok_payload(
            {"deletion": {**deletion_json(deletion), **_inventory_json(deletion, recipients)}}
        ),
        [_summary_line(deletion), *_inventory_lines(deletion, recipients)],
        json_mode=args.json,
    )
    return 0
