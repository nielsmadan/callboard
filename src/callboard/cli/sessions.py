import argparse
import os
from collections.abc import Mapping, Sequence
from contextlib import closing

from callboard.bellhop_client import Caller
from callboard.cli.context import bellhop, settings
from callboard.cli.presentation import diagnostic, emit
from callboard.errors import CallboardError
from callboard.identity import live_sessions, session_handles
from callboard.jsonout import ok_payload
from callboard.models import LiveSession, Runtime
from callboard.paths import store_path
from callboard.store import (
    exact_opencode_handles,
    open_readonly,
    participants,
    read_transaction,
)
from callboard.text import one_line


def matching_sessions(
    args: argparse.Namespace, caller: Caller, *, probe: bool
) -> tuple[list[LiveSession], list[str]]:
    cwd = os.path.abspath(args.cwd) if args.cwd is not None else None
    listed, warnings = live_sessions(
        caller, session_id=args.session, title=args.title, cwd=cwd, probe=probe
    )
    matches = [
        session
        for session in listed
        if (args.session is None or session.session_id == args.session)
        and (args.title is None or session.title == args.title)
        and (cwd is None or session.cwd == cwd)
    ]
    return matches, warnings


def _session_json(session: LiveSession, handle: str | None) -> dict[str, object]:
    return {
        "session_id": session.session_id,
        "harness": session.harness,
        "title": session.title,
        "cwd": session.cwd,
        "handle": handle,
        "reachable": session.reachable,
        "reachability_checked": session.reachability_checked,
    }


def require_unique_session(matches: Sequence[LiveSession], warnings: Sequence[str]) -> LiveSession:
    if not matches:
        raise CallboardError("no live session matches", code="session_not_found", warnings=warnings)
    if len(matches) > 1:
        candidates = ", ".join(
            one_line(f"{s.session_id} {s.harness} {s.title or '-'} {s.cwd or '-'}") for s in matches
        )
        raise CallboardError(
            f"more than one live session matches; use --session ID ({candidates})",
            code="session_ambiguous",
            warnings=warnings,
            extra={
                "candidates": [
                    {"session_id": session.session_id, "title": session.title, "cwd": session.cwd}
                    for session in matches
                ]
            },
        )
    return matches[0]


def _reachability(session: LiveSession) -> str:
    if not session.reachability_checked:
        return "unchecked"
    return "yes" if session.reachable else "no"


def _session_lines(matches: Sequence[LiveSession], handles: Mapping[str, str]) -> list[str]:
    if not matches:
        return ["no matching sessions"]
    rows = [("session id", "harness", "title", "cwd", "handle", "reachable")] + [
        (
            one_line(session.session_id),
            one_line(session.harness),
            one_line(session.title or "-"),
            one_line(session.cwd or "-"),
            handles.get(session.session_id, "-"),
            _reachability(session),
        )
        for session in matches
    ]
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _print_field(field: str, value: str | None, warnings: Sequence[str]) -> int:
    if value is None:
        raise CallboardError(
            f"session has no {field}", code="session_field_missing", warnings=warnings
        )
    for warning in warnings:
        diagnostic(warning)
    print(value)
    return 0


def sessions(args: argparse.Namespace, runtime: Runtime) -> int:
    matches, warnings = matching_sessions(
        args, bellhop(runtime, settings(runtime)), probe=args.field is None
    )
    if args.field:
        selected = require_unique_session(matches, warnings)
        if args.field == "cwd":
            return _print_field(args.field, selected.cwd, warnings)
        if args.field == "session_id":
            return _print_field(args.field, selected.session_id, warnings)
    conn = open_readonly(store_path(runtime.env))
    if conn is None:
        members = []
        exact_opencode: frozenset[str] = frozenset()
    else:
        with closing(conn), read_transaction(conn):
            members = participants(conn)
            exact_opencode = exact_opencode_handles(conn, [member.handle for member in members])
    handles, ambiguous = session_handles(matches, members, exact_opencode=exact_opencode)
    warnings.extend(one_line(warning) for warning in ambiguous)
    if args.field == "handle":
        return _print_field(args.field, handles.get(matches[0].session_id), warnings)
    for warning in warnings:
        diagnostic(warning)
    rows = [_session_json(session, handles.get(session.session_id)) for session in matches]
    emit(
        ok_payload({"sessions": rows}, warnings),
        _session_lines(matches, handles),
        json_mode=args.json,
    )
    return 0
