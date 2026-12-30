import argparse
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict

from callboard.bellhop_client import Caller
from callboard.cli.context import active_caller, bellhop, draft_of, screen_text, settings
from callboard.cli.presentation import diagnostic, emit
from callboard.config import Config
from callboard.conversations import clean_text
from callboard.deletion import (
    REASON_LIMIT,
    clean_store,
    delete_message,
    deletion_recipients,
    find_deletion,
    original_body,
    quote_match,
    reason_quotes_message,
    recent_deletions,
    waiting_replies,
)
from callboard.errors import CallboardError
from callboard.identity import caller_session, participant_for_session
from callboard.jsonout import ok_payload
from callboard.models import Deletion, DeletionRecipient, Runtime, WaitingReply
from callboard.paths import store_path
from callboard.ping import confirm_before_deletion, ring_notices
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
            "a deletion reason must be screened and screening is off; pass --no-reason or run:"
            " callboard security setup",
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
    deletion: Deletion, recipients: Sequence[DeletionRecipient], replies: Sequence[WaitingReply]
) -> dict[str, object]:
    return {
        "observed_handle": deletion.observed_handle,
        "waiting_replies": [asdict(item) for item in replies],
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


def _reply_line(item: WaitingReply) -> str:
    outcome = "failed" if item.state == "failed" else "is expected to fail"
    return f"  reply {item.message_id} from {item.sender} to {item.recipient} {outcome}"


def _inventory_lines(
    deletion: Deletion, recipients: Sequence[DeletionRecipient], replies: Sequence[WaitingReply]
) -> list[str]:
    peers = ", ".join(deletion.peer_locations) or "none recorded"
    unidentified = (
        f"; {deletion.queued_unidentified} queued payloads could not be identified"
        if deletion.queued_unidentified
        else ""
    )
    observed = (
        [f"session handle observed, not verified: {deletion.observed_handle}"]
        if deletion.observed_handle
        else []
    )
    return [
        *observed,
        f"queued copies canceled: {deletion.queued_canceled}{unidentified}",
        f"peer locations: {peers}{'' if deletion.peer_locations_complete else ' (incomplete)'}",
        *(_recipient_line(item) for item in recipients),
        *(_reply_line(item) for item in replies),
    ]


def _unnotified(message_id: str, recipients: Sequence[DeletionRecipient]) -> list[str]:
    return [
        f"{message_id} for {item.recipient}: notice {item.notice}"
        f"{f' ({item.notice_detail})' if item.notice_detail else ''}"
        for item in recipients
        if item.notice not in (None, "stored")
    ]


def _observed_handle(conn: sqlite3.Connection, bell: Caller) -> str | None:
    try:
        found = participant_for_session(conn, caller_session(bell))
    except CallboardError:
        return None
    return None if found is None else found.handle


def _delete(
    conn: sqlite3.Connection,
    message_id: str,
    sender: str | None,
    config: Config,
    runtime: Runtime,
    *,
    no_reason: bool = False,
) -> tuple[Deletion, bool, list[str], bool]:
    existing = find_deletion(conn, message_id)
    if existing is not None and sender in (None, existing.sender):
        return existing, False, [], clean_store(conn)
    _, _, body = original_body(conn, message_id, sender=sender)
    if no_reason:
        reason: str | None = None
    else:
        reason = _reason(runtime)
        if (matched := quote_match(reason, body)) is not None:
            raise reason_quotes_message(matched)
        _screen_reason(conn, message_id, reason, sender or OPERATOR, config, runtime)
    bell = bellhop(runtime, config)
    observed = _observed_handle(conn, bell) if sender is None else None
    warnings = confirm_before_deletion(conn, message_id, bell, runtime.clock())
    deletion, created = delete_message(
        conn,
        message_id,
        reason,
        runtime.clock(),
        sender=sender,
        observed=observed,
    )
    if created:
        ring_notices(conn, bell, runtime.clock(), message_id)
        warnings += _unnotified(message_id, deletion_recipients(conn, message_id))
    return deletion, created, warnings, clean_store(conn)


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
        deletion, created, issues, store_cleaned = _delete(
            conn, message_id, caller.handle, config, runtime, no_reason=args.no_reason
        )
        own = [item for item in waiting_replies(conn, message_id) if item.sender == caller.handle]
    expected, failed = (
        len({item.message_id for item in own if item.state == state})
        for state in ("expected_to_fail", "failed")
    )
    replies = (
        [f"your replies that depend on it: {expected} expected to fail, {failed} failed"]
        if own
        else []
    )
    incomplete = (
        f"{message_id} is deleted; some recipients known to have the text were not notified, or a"
        " delivery check did not complete;"
        f" the local operator can run: callboard admin deletion {message_id}"
    )
    warnings = [incomplete] if issues else []
    if not store_cleaned:
        warnings.append(
            "the old text may still be in the store's files; run the same command again"
        )
    for warning in warnings:
        diagnostic(warning)
    status = "deleted" if created else "already deleted"
    emit(
        ok_payload(
            {
                "deletion": deletion_json(deletion),
                "already_deleted": not created,
                "store_cleaned": store_cleaned,
                "own_waiting_replies": {"expected_to_fail": expected, "failed": failed},
            },
            warnings,
        ),
        [f"{status}: {_summary_line(deletion)}", *replies],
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
        deletion, created, warnings, store_cleaned = _delete(
            conn, message_id, None, config, runtime, no_reason=args.no_reason
        )
        recipients = deletion_recipients(conn, message_id)
        replies = waiting_replies(conn, message_id)
    if not store_cleaned:
        warnings.append(
            "the old text may still be in the store's files; run the same command again"
        )
    for warning in warnings:
        diagnostic(warning)
    status = "deleted" if created else "already deleted"
    emit(
        ok_payload(
            {
                "deletion": {
                    **deletion_json(deletion),
                    **_inventory_json(deletion, recipients, replies),
                },
                "already_deleted": not created,
                "store_cleaned": store_cleaned,
            },
            warnings,
        ),
        [f"{status}: {_summary_line(deletion)}", *_inventory_lines(deletion, recipients, replies)],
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
        replies: list[WaitingReply] = []
        if message_id is not None:
            raise CallboardError(f"no deletion recorded for {message_id}", code="message_not_found")
    else:
        with closing(conn), read_transaction(conn):
            if message_id is None:
                found, recipients, replies = recent_deletions(conn, args.limit), [], []
            else:
                found = [_recorded(message_id, find_deletion(conn, message_id))]
                recipients = deletion_recipients(conn, message_id)
                replies = waiting_replies(conn, message_id)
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
            {
                "deletion": {
                    **deletion_json(deletion),
                    **_inventory_json(deletion, recipients, replies),
                }
            }
        ),
        [_summary_line(deletion), *_inventory_lines(deletion, recipients, replies)],
        json_mode=args.json,
    )
    return 0
