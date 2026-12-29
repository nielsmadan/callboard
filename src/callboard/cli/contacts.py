import argparse
import sqlite3
from contextlib import closing
from typing import NamedTuple

from callboard.cli.context import bellhop, settings
from callboard.cli.presentation import diagnostic, emit
from callboard.errors import CallboardError
from callboard.identity import (
    OPENCODE_HARNESS,
    contact_inventory,
    resolve_caller,
    validate_handle,
)
from callboard.jsonout import ok_payload
from callboard.models import Runtime
from callboard.paths import store_path
from callboard.store import (
    contact_rows,
    contacts_schema_usable,
    exact_opencode_handles,
    open_readonly,
    read_transaction,
)


class _Inventory(NamedTuple):
    rows: list[dict[str, object]]
    complete: bool


def _exact_opencode_matches(
    route: str, sessions: list[dict[str, object]], agents: list[dict[str, object]]
) -> tuple[list[dict[str, object]], bool]:
    listed = [item for item in sessions if item.get("session_id") == route]
    matching = [
        item
        for item in listed
        if item.get("agent") is None and item.get("harness") == OPENCODE_HARNESS
    ]
    claimed = any(
        isinstance(binding := item.get("binding"), dict)
        and binding.get("state") == "live"
        and binding.get("session_id") == route
        for item in agents
    )
    return matching, claimed or len(matching) != len(listed)


def _status(
    row: sqlite3.Row,
    session_inventory: _Inventory,
    agent_inventory: _Inventory,
    as_of: str,
    *,
    exact_opencode: bool,
) -> dict[str, object]:
    sessions, sessions_complete = session_inventory
    agents, agents_complete = agent_inventory
    route = row["route"] if row["pruned_at"] is None else None
    remote = "/" in row["handle"]
    away = (
        None
        if remote
        else bool(
            row["away_handle"] is not None
            and (row["away_ends_at"] is None or row["away_ends_at"] > as_of)
        )
    )
    matching_agents = [
        item
        for item in agents
        if item.get("agent") == route and route is not None and not exact_opencode
    ]
    bound = {
        binding.get("session_id")
        for item in matching_agents
        if isinstance(binding := item.get("binding"), dict) and binding.get("state") == "live"
    }
    matching = (
        [
            item
            for item in sessions
            if route is not None
            and (
                item.get("session_id") == route
                or item.get("agent") == route
                or item.get("session_id") in bound
            )
        ]
        if not remote
        else []
    )
    aliases = [item for item in sessions if route is not None and item.get("agent") == route]
    conflict = len(matching_agents) > 1
    if exact_opencode:
        matching, conflict = _exact_opencode_matches(row["route"], sessions, agents)
    elif matching_agents:
        conflict = conflict or any(item.get("session_id") not in bound for item in aliases)
        matching = [item for item in matching if item.get("session_id") in bound]
    elif agents_complete and aliases:
        conflict = True
    if conflict:
        matching = []
    session = matching[0] if len(matching) == 1 else None
    presence = (
        "running"
        if session
        else "not listed"
        if sessions_complete
        and agents_complete
        and not remote
        and route is not None
        and len(matching) == 0
        and not conflict
        and not bound
        else "unknown"
    )
    checked = session.get("reachability_checked") if session else None
    reachable = session.get("reachable") if session else None
    phase = session.get("phase") if session else None
    checked = checked if isinstance(checked, bool) else False if session else None
    configured = any(item.get("configured") is True for item in matching_agents)
    blocked = any(
        isinstance(binding := item.get("binding"), dict)
        and (
            binding.get("state") == "starting"
            or (
                binding.get("state") == "failed"
                and isinstance(binding.get("detail"), str)
                and binding["detail"].startswith("start failed")
            )
        )
        for item in matching_agents
    )
    if remote:
        ring = "unknown"
    elif route is None:
        ring = "no route"
    elif row["attention"] in {"mute", "mentions"}:
        ring = "suppressed"
    elif away:
        ring = "suppressed" if exact_opencode else "held (away)"
    elif session and checked and isinstance(reachable, bool):
        ring = "reachable" if reachable else "unreachable"
    elif session:
        ring = "unknown"
    elif presence == "not listed" and configured and not blocked:
        ring = "wakeable"
    elif presence == "not listed" and agents_complete and not blocked:
        ring = "no route"
    else:
        ring = "unknown"
    return {
        "handle": row["handle"],
        "presence": presence,
        "away": away,
        "ring": ring,
        "route_checked": checked,
        "phase": phase
        if isinstance(phase, str)
        and phase in {"idle", "working", "permission", "compacting", "unknown"}
        else None,
        "phase_observed_at": session.get("observed_at")
        if session and isinstance(session.get("observed_at"), str)
        else None,
        "last_sent_at": row["last_sent_at"],
        "last_received_at": row["last_received_at"],
        "unread_by_them": row["unread_by_them"],
        "unread_by_me": row["unread_by_me"],
    }


def _lines(rows: list[dict[str, object]]) -> list[str]:
    if not rows:
        return ["no contacts"]
    headers = (
        "Contact",
        "Session",
        "Away",
        "Ring",
        "Last from me",
        "Last from them",
        "Unread by them",
        "Unread by me",
    )
    fields = (
        "handle",
        "presence",
        "away",
        "ring",
        "last_sent_at",
        "last_received_at",
        "unread_by_them",
        "unread_by_me",
    )

    def cell(value: object) -> str:
        return (
            "—"
            if value is None
            else "yes"
            if value is True
            else "no"
            if value is False
            else str(value)
        )

    table = [
        headers,
        *(
            tuple("@" + str(row[key]) if key == "handle" else cell(row[key]) for key in fields)
            for row in rows
        ),
    ]
    widths = [max(len(value) for value in column) for column in zip(*table, strict=True)]
    return [
        "  ".join(value.ljust(width) for value, width in zip(line, widths, strict=True)).rstrip()
        for line in table
    ]


def contacts(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None:
        validate_handle(args.as_handle, "--as")
    bell = bellhop(runtime, settings(runtime))
    conn = open_readonly(store_path(runtime.env))
    if conn is None:
        raise CallboardError(
            "cannot tell who you are; run: callboard join <handle>", code="identity_not_found"
        )
    with closing(conn), read_transaction(conn):
        if not contacts_schema_usable(conn):
            raise CallboardError(
                "store needs upgrading; run another callboard command to migrate it",
                code="store_unavailable",
            )
        try:
            caller = resolve_caller(conn, args.as_handle, bell, strict_deadline=True)
        except CallboardError as error:
            if args.as_handle is not None or runtime.env.get("CALLBOARD_AS"):
                raise
            raise CallboardError(
                "cannot resolve calling identity; pass --as HANDLE or run: callboard join <handle>",
                code=error.code,
            ) from error
        rows = contact_rows(conn, caller.handle, include_archived=args.include_archived)
        exact_opencode = exact_opencode_handles(conn, [row["handle"] for row in rows])
    sessions: list[dict[str, object]] = []
    agents: list[dict[str, object]] = []
    sessions_complete = agents_complete = False
    warnings: list[str] = []
    if any(
        "/" not in row["handle"] and row["route"] is not None and row["pruned_at"] is None
        for row in rows
    ):
        sessions, sessions_complete, found = contact_inventory(
            bell, "sessions", ["--no-probe"] if args.no_probe else []
        )
        warnings.extend(found)
        agents, agents_complete, found = contact_inventory(bell, "agents", [])
        warnings.extend(found)
    as_of = runtime.clock()
    result = [
        _status(
            row,
            _Inventory(sessions, sessions_complete),
            _Inventory(agents, agents_complete),
            as_of,
            exact_opencode=row["handle"] in exact_opencode,
        )
        for row in rows
    ]
    for warning in warnings:
        diagnostic(warning)
    emit(
        ok_payload({"as_of": as_of, "contacts": result}, warnings),
        _lines(result),
        json_mode=args.json,
    )
    return 0
