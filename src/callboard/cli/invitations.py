import argparse
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace

from callboard.bellhop_client import Caller, resumed
from callboard.cli.context import (
    active_caller,
    as_caller,
    bellhop,
    body_of,
    ring,
    settings,
    settle_read,
)
from callboard.cli.presentation import diagnostic, emit
from callboard.cli.rendering import receipt_table
from callboard.cli.sessions import matching_sessions, require_unique_session
from callboard.errors import CallboardError
from callboard.identity import (
    caller_session,
    identity_source,
    participant_for_session,
    session_routes,
    whoami,
)
from callboard.jsonout import ok_payload
from callboard.models import Invitation, LiveSession, Participant, Runtime
from callboard.paths import store_path
from callboard.ping import refresh_invitation
from callboard.store import (
    insert_invitation,
    invitation_with_current_receipt,
    mark_invitation_read,
    open_store,
    record_agent_activity,
    require_invitation,
    write,
)
from callboard.text import one_line, visible


def _create(conn: sqlite3.Connection, target: LiveSession, draft: Invitation) -> Invitation:
    with write(conn):
        participant = participant_for_session(conn, target)
        recipient = participant.handle if participant else None
        if recipient == draft.sender:
            raise CallboardError("cannot send an invitation to yourself", code="usage")
        item = replace(draft, recipient=recipient)
        insert_invitation(conn, item)
    return item


def _invitation_json(item: Invitation) -> dict[str, object]:
    return {
        "id": item.id,
        "sender": item.sender,
        "session_id": item.session_id,
        "recipient": item.recipient,
        "body": item.body,
        "created_at": item.created_at,
    }


def _receipt_json(item: Invitation) -> dict[str, object]:
    return {
        "recipient": item.recipient,
        "ping": "idle",
        "effective_ping": item.effective_ping,
        "ping_state": item.ping_state,
        "bellhop_id": item.bellhop_id,
        "inline": False,
        "read_at": item.read_at,
    }


def _receipt_lines(item: Invitation) -> list[str]:
    row = (
        one_line(item.recipient or item.session_id),
        "idle",
        item.effective_ping or "-",
        item.ping_state,
        item.read_at or "-",
    )
    return receipt_table(("recipient", "ping", "effective", "state", "read"), [row])


def _report(
    item: Invitation, warnings: Sequence[str], lines: Sequence[str], *, json_mode: bool
) -> int:
    for warning in warnings:
        diagnostic(warning)
    fields = {
        "invitation": _invitation_json(item),
        "receipts": [_receipt_json(item)],
    }
    emit(ok_payload(fields, warnings), lines, json_mode=json_mode)
    return 0


def _ring(
    conn: sqlite3.Connection, item: Invitation, bell: Caller, runtime: Runtime
) -> tuple[Invitation, list[str]]:
    try:
        warnings = ring(conn, item.id, bell, runtime.clock(), runtime.trace)
        return invitation_with_current_receipt(conn, item), warnings
    except sqlite3.Error as error:
        raise CallboardError(
            f"stored {item.id}, then failed: {error}",
            code="store_unavailable",
            extra={"invitation": _invitation_json(item)},
        ) from error
    except KeyboardInterrupt as error:
        raise CallboardError(
            f"stored {item.id}, then interrupted",
            code="interrupted",
            extra={"invitation": _invitation_json(item)},
        ) from error


def invite(args: argparse.Namespace, runtime: Runtime) -> int:
    if all(value is None for value in (args.session, args.title, args.cwd)):
        raise CallboardError("select a live session with --session, --title or --cwd", code="usage")
    body = body_of(args.text, runtime)
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        matches, warnings = matching_sessions(args, bell, probe=False)
        target = require_unique_session(matches, warnings)
        paused = time.monotonic()
        draft = Invitation(
            f"ci_{runtime.token()}", caller.handle, target.session_id, body, runtime.clock()
        )
        item = _create(conn, target, draft)
        item, ring_warnings = _ring(conn, item, resumed(bell, paused), runtime)
    warnings.extend(ring_warnings)
    runtime.trace(
        "invited",
        invitation=item.id,
        session_id=item.session_id,
        sender=item.sender,
        recipient=item.recipient,
        ping_state=item.ping_state,
        bellhop_id=item.bellhop_id,
        warning_count=len(warnings) or None,
    )
    line = f"sent {item.id} to session {one_line(item.session_id)}"
    return _report(item, warnings, [line], json_mode=args.json)


def _explicit_recipient(caller: Participant, item: Invitation, bell: Caller) -> bool:
    if caller.route is None:
        return False
    try:
        session = whoami(bell)
    except CallboardError:
        return False
    return session.session_id == item.session_id and caller.route in session_routes(session)


def _visible_invitation(
    conn: sqlite3.Connection, identifier: str, as_handle: str | None, bell: Caller, now: str
) -> tuple[Invitation, bool]:
    if identity_source(as_handle, bell.env) == "session":
        session = caller_session(bell)
        item = require_invitation(conn, identifier)
        if session.session_id == item.session_id:
            return item, True
        caller = participant_for_session(conn, session)
        if (
            caller is not None
            and caller.handle == item.sender
            and (caller.kind != "agent" or record_agent_activity(conn, caller.handle, now))
        ):
            return item, False
    else:
        caller = active_caller(conn, as_handle, bell, now)
        item = require_invitation(conn, identifier)
        if caller.handle == item.sender:
            return item, False
        if _explicit_recipient(caller, item, bell):
            return item, True
    raise CallboardError(f"no invitation {identifier}", code="message_not_found")


def read_invitation(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    now = runtime.clock()
    with closing(open_store(store_path(runtime.env))) as conn:
        item, is_recipient = _visible_invitation(conn, args.ref, args.as_handle, bell, now)
        waiting_rings = (
            mark_invitation_read(conn, item.id, now) if is_recipient and not args.peek else []
        )
        sender, session = item.sender, one_line(item.session_id)
        lines = [f"{item.id}  {item.created_at}  {sender} invited session {session}"]
        lines.extend(f"  {line}" for line in visible(item.body).split("\n"))
        emit(
            ok_payload({"invitation": _invitation_json(item), "peek": args.peek}),
            lines,
            json_mode=args.json,
        )
        settle_read(conn, waiting_rings, bell, runtime)
    return 0


def invitation_receipts(args: argparse.Namespace, runtime: Runtime) -> int:
    bell = bellhop(runtime, settings(runtime))
    now = runtime.clock()
    with closing(open_store(store_path(runtime.env))) as conn:
        item, _ = _visible_invitation(conn, args.message_id, args.as_handle, bell, now)
        current, warnings = refresh_invitation(conn, item, bell, now)
    return _report(current, warnings, _receipt_lines(current), json_mode=args.json)
