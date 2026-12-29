import sqlite3
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from time import monotonic
from uuid import UUID

from callboard.bellhop_client import (
    NATIVE_HARNESSES,
    Caller,
    agent_inventory_issues,
    call,
    error_code,
    listed_agent_bindings,
    parse_agent_inventory,
    parse_agents,
    parse_configured_agent,
    parse_configured_agents,
    parse_live_sessions,
    parse_session_inventory,
    parse_sessions,
    parse_whoami,
    reclaim_agent_inventory,
    reclaim_session_harnesses,
    require_ok,
    warnings_of,
)
from callboard.codes import USAGE_EXIT
from callboard.errors import CallboardError
from callboard.models import BellhopSession, ConfiguredAgent, LiveSession, Participant
from callboard.refs import validate_handle, validate_target
from callboard.store import participant, participants_with_route

__all__ = [
    "JOIN_HINT",
    "caller_session",
    "configured_agent",
    "contact_inventory",
    "identity_source",
    "join_whoami",
    "live_routes",
    "live_sessions",
    "native_route",
    "participant_for_session",
    "reclaimable",
    "require_human",
    "resolve_caller",
    "route_inventory",
    "route_of",
    "running_routes",
    "session_handles",
    "session_routes",
    "validate_handle",
    "validate_target",
    "verified_routes",
    "whoami",
]

JOIN_HINT = "run: callboard join <handle>"


def _bellhop(name: str, caller: Caller) -> dict[str, object]:
    return require_ok(call(caller, [name, "--json"]), name)


def whoami(caller: Caller, *, strict_deadline: bool = False) -> BellhopSession:
    if strict_deadline:
        return parse_whoami(require_ok(call(caller, ["whoami", "--json"], worst=0), "whoami"))
    return parse_whoami(_bellhop("whoami", caller))


def join_whoami(caller: Caller) -> tuple[BellhopSession, str | None]:
    reply = call(caller, ["whoami", "--json"])
    payload = require_ok(reply, "whoami")
    session = parse_whoami(payload)
    row = payload.get("session")
    harness = row.get("harness") if isinstance(row, dict) else None
    verified = (
        reply.exit_code == 0
        and payload.get("warnings") == []
        and isinstance(row, dict)
        and "agent" in row
        and row["agent"] is None
        and isinstance(harness, str)
        and harness in NATIVE_HARNESSES
    )
    return session, harness if verified and isinstance(harness, str) else None


def live_routes(caller: Caller) -> frozenset[str]:
    return parse_sessions(_bellhop("sessions", caller)) | parse_agents(_bellhop("agents", caller))


def configured_agent(caller: Caller, handle: str) -> ConfiguredAgent | None:
    try:
        reply = call(caller, ["agents", "--json", "--read-only"], worst=0)
        if reply.exit_code:
            return None
        payload = require_ok(reply, "agents")
        return parse_configured_agent(payload, handle)
    except CallboardError:
        return None


def route_inventory(caller: Caller) -> tuple[set[str], set[str], bool, list[str]]:
    listed: set[str] = set()
    configured: set[str] = set()
    warnings: list[str] = []
    session_ids: set[str] = set()
    bindings: dict[str, str] = {}
    for name in ("sessions", "agents"):
        try:
            flags = ["--read-only", "--no-probe"] if name == "sessions" else ["--read-only"]
            reply = call(caller, [name, "--json", *flags])
            if reply.exit_code != 0 and reply.payload.get("status") == "ok":
                raise CallboardError(
                    f"bellhop {name} exited {reply.exit_code} despite an ok response",
                    code="bellhop_failed",
                )
            payload = require_ok(reply, name)
            try:
                if name == "sessions":
                    parse_session_inventory(payload)
                else:
                    parse_agent_inventory(payload)
            except CallboardError as error:
                if not str(error).startswith(f"incomplete bellhop {name} inventory;"):
                    raise
                warnings.append(str(error))
                payload = {**payload, "warnings": []}
            if name == "sessions":
                sessions = parse_session_inventory(payload)
                session_ids = {session.session_id for session in sessions}
                listed.update(route for session in sessions for route in session_routes(session))
            else:
                _, bindings = parse_agent_inventory(payload)
                configured.update(parse_configured_agents(payload))
                listed.update(listed_agent_bindings(payload, session_ids))
                warnings.extend(agent_inventory_issues(payload))
        except CallboardError as error:
            warnings.append(str(error))
    listed.update(name for name, session_id in bindings.items() if session_id in session_ids)
    return listed, configured, not warnings, warnings


def contact_inventory(
    caller: Caller, name: str, flags: list[str]
) -> tuple[list[dict[str, object]], bool, list[str]]:
    try:
        reply = call(caller, [name, "--json", "--read-only", *flags], worst=0)
        payload = require_ok(reply, name)
        rows = payload.get(name)
        raw_warnings = payload.get("warnings")
        if (
            reply.exit_code
            or not isinstance(rows, list)
            or not isinstance(raw_warnings, list)
            or any(not isinstance(warning, str) for warning in raw_warnings)
        ):
            raise CallboardError(
                f"bellhop {name} returned invalid inventory", code="bellhop_failed"
            )
        warnings = warnings_of(payload)
        validator = parse_session_inventory if name == "sessions" else parse_agent_inventory
        try:
            validator(payload)
            complete = True
        except CallboardError:
            complete = False
        validated: list[dict[str, object]] = []
        for row in rows:
            if not isinstance(row, dict):
                warnings.append(f"bellhop {name} returned an invalid row")
                complete = False
                continue
            try:
                validator({name: [row], "warnings": []})
            except CallboardError:
                warnings.append(f"bellhop {name} returned an invalid row")
                complete = False
            else:
                validated.append(row)
        if name == "agents":
            issues = agent_inventory_issues({"agents": validated, "warnings": []})
            warnings.extend(issues)
            complete = complete and not issues
        else:
            ids = [row["session_id"] for row in validated]
            if len(ids) != len(set(ids)):
                warnings.append("bellhop sessions returned duplicate session ids")
                complete = False
                validated = [row for row in validated if ids.count(row["session_id"]) == 1]
        if not complete and not warnings:
            warnings.append(f"bellhop {name} returned an incomplete inventory")
        public_warnings = [f"bellhop {name} inventory reported warnings"] if warnings else []
        return validated, complete, public_warnings
    except CallboardError:
        return [], False, [f"bellhop {name} inventory unavailable"]


def _native_id(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def native_route(session: BellhopSession | None, harness: str | None) -> str | None:
    if session is None or harness is None or session.agent is not None:
        return None
    return session.session_id if _native_id(session.session_id) else None


def reclaimable(
    caller: Caller, handle: str, old_route: str, claimant: BellhopSession, harness: str
) -> bool | None:
    if (
        claimant.agent is not None
        or not _native_id(old_route)
        or not _native_id(claimant.session_id)
    ):
        return False
    try:
        sessions_reply = call(caller, ["sessions", "--json", "--read-only", "--no-probe"], worst=0)
        if sessions_reply.exit_code:
            return None
        sessions_payload = require_ok(sessions_reply, "sessions")
        if sessions_payload.get("warnings") != []:
            return None
        sessions = parse_session_inventory(sessions_payload)
        harnesses = reclaim_session_harnesses(sessions_payload)
        ids = [session.session_id for session in sessions]
        claimant_rows = [
            session for session in sessions if session.session_id == claimant.session_id
        ]
        aliases = {session.agent for session in sessions if session.agent is not None}
        if (
            len(ids) != len(set(ids))
            or len(claimant_rows) != 1
            or claimant_rows[0].agent is not None
            or harnesses.get(claimant.session_id) != harness
            or old_route in ids
            or old_route in aliases
            or claimant.session_id in aliases
        ):
            return False
        agents_reply = call(caller, ["agents", "--json", "--read-only"], worst=0)
        if agents_reply.exit_code:
            return None
        agents_payload = require_ok(agents_reply, "agents")
        if agents_payload.get("warnings") != []:
            return None
        names, configured, bound = reclaim_agent_inventory(agents_payload)
    except CallboardError:
        return None
    return (
        monotonic() < caller.deadline
        and handle not in configured
        and old_route not in names
        and claimant.session_id not in names
        and old_route not in bound
        and claimant.session_id not in bound
    )


def verified_routes(caller: Caller) -> frozenset[str]:
    sessions = parse_session_inventory(_bellhop("sessions", caller))
    session_ids = {session.session_id for session in sessions}
    protected, bindings = parse_agent_inventory(_bellhop("agents", caller))
    if set(bindings.values()) - session_ids:
        sessions.extend(parse_session_inventory(_bellhop("sessions", caller)))
        session_ids.update(session.session_id for session in sessions)
    aliases = frozenset(name for name, session_id in bindings.items() if session_id in session_ids)
    return (
        protected
        | aliases
        | frozenset(route for session in sessions for route in session_routes(session))
    )


def live_sessions(
    caller: Caller,
    *,
    session_id: str | None,
    title: str | None,
    cwd: str | None,
    probe: bool,
) -> tuple[list[LiveSession], list[str]]:
    filters = [
        f"--{key}={value}"
        for key, value in (("session", session_id), ("title", title), ("cwd", cwd))
        if value is not None
    ]
    options = [*filters, *([] if probe else ["--no-probe"])]
    reply = call(caller, ["sessions", "--json", *options])
    legacy = (
        bool(options) and reply.exit_code == USAGE_EXIT and error_code(reply.payload) == "usage"
    )
    payload = _bellhop("sessions", caller) if legacy else require_ok(reply, "sessions")
    warnings = warnings_of(payload)
    if legacy:
        warnings = [f"unfiltered bellhop sessions: {warning}" for warning in warnings]
    return parse_live_sessions(payload), warnings


def running_routes(caller: Caller) -> tuple[frozenset[str], list[str]]:
    sessions, warnings = live_sessions(caller, session_id=None, title=None, cwd=None, probe=False)
    running = {session.session_id for session in sessions}
    routes = frozenset(route for session in sessions for route in session_routes(session))
    if not running:
        return routes, warnings
    try:
        _, bindings = parse_agent_inventory(_bellhop("agents", caller))
    except CallboardError as error:
        return routes, [*warnings, f"cannot list bellhop agents: {error}"]
    aliases = frozenset(name for name, session_id in bindings.items() if session_id in running)
    return routes | aliases, warnings


def route_of(session: BellhopSession) -> str:
    return session.agent or session.session_id


def _explicit(
    conn: sqlite3.Connection, handle: str, source: str, join_flags: str = ""
) -> Participant:
    found = participant(conn, validate_handle(handle, source))
    if found is None:
        raise CallboardError(
            f"{source}: no participant '{handle}'; run: callboard join {handle}{join_flags}",
            code="unknown_handle",
        )
    return found


def require_human(conn: sqlite3.Connection, handle: str, verb: str) -> None:
    if _explicit(conn, handle, "--as", " --human").kind != "human":
        raise CallboardError(
            f"--as: '{handle}' is an agent; {verb} takes a human handle", code="usage"
        )


def _participant_for(
    session: BellhopSession, lookup: Callable[[str], Sequence[Participant]]
) -> Participant | None:
    for route in session_routes(session):
        matches = lookup(route)
        if len(matches) > 1:
            handles = ", ".join(match.handle for match in matches)
            raise CallboardError(
                f"this session is joined as {handles}; pass --as HANDLE",
                code="identity_ambiguous",
            )
        if matches:
            return matches[0]
    return None


def participant_for_session(
    conn: sqlite3.Connection, session: BellhopSession
) -> Participant | None:
    return _participant_for(session, lambda route: participants_with_route(conn, route))


def session_handles(
    sessions: Sequence[LiveSession], members: Sequence[Participant]
) -> tuple[dict[str, str], list[str]]:
    by_route: dict[str, list[Participant]] = defaultdict(list)
    for participant_row in members:
        if participant_row.route is not None:
            by_route[participant_row.route].append(participant_row)
    handles: dict[str, str] = {}
    warnings: list[str] = []
    for session in sessions:
        try:
            member = _participant_for(session, lambda route: by_route.get(route, ()))
        except CallboardError as error:
            warnings.append(f"{session.session_id}: {error}")
        else:
            if member is not None:
                handles[session.session_id] = member.handle
    return handles, warnings


def identity_source(as_handle: str | None, env: Mapping[str, str]) -> str:
    if as_handle:
        return "--as"
    return "CALLBOARD_AS" if env.get("CALLBOARD_AS") else "session"


def session_routes(session: BellhopSession) -> tuple[str, ...]:
    return tuple(route for route in (session.agent, session.session_id) if route)


def caller_session(caller: Caller, *, strict_deadline: bool = False) -> BellhopSession:
    try:
        return whoami(caller, strict_deadline=strict_deadline)
    except CallboardError as error:
        if error.code != "not_in_session":
            raise
        raise CallboardError(
            f"cannot tell who you are; {error}; {JOIN_HINT}", code="identity_not_found"
        ) from error


def resolve_caller(
    conn: sqlite3.Connection,
    as_handle: str | None,
    caller: Caller,
    *,
    strict_deadline: bool = False,
) -> Participant:
    if as_handle:
        return _explicit(conn, as_handle, "--as")
    if caller.env.get("CALLBOARD_AS"):
        return _explicit(conn, caller.env["CALLBOARD_AS"], "CALLBOARD_AS")
    found = participant_for_session(conn, caller_session(caller, strict_deadline=strict_deadline))
    if found is None:
        raise CallboardError(
            f"this session has not joined callboard; {JOIN_HINT}", code="identity_not_found"
        )
    return found
