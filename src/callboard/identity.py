import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from callboard.bellhop_client import (
    NATIVE_HARNESSES,
    Caller,
    Reply,
    agent_inventory_issues,
    call,
    claimed_agent_sessions,
    error_code,
    listed_agent_bindings,
    parse_agent_inventory,
    parse_agents,
    parse_configured_agent,
    parse_configured_agents,
    parse_live_sessions,
    parse_session_inventory,
    parse_sessions,
    parse_verified_agent_inventory,
    parse_verified_session_inventory,
    parse_whoami,
    reclaim_agent_inventory,
    reclaim_session_harnesses,
    require_ok,
    warnings_of,
)
from callboard.codes import USAGE_EXIT
from callboard.config import Config
from callboard.errors import CallboardError
from callboard.mentions import BROADCASTS
from callboard.models import (
    BellhopSession,
    ConfiguredAgent,
    JoinOutcome,
    LiveSession,
    Participant,
    ParticipantKind,
    RunningRoutes,
)
from callboard.refs import (
    is_opencode_session_id,
    is_uuid_session_id,
    validate_handle,
    validate_target,
)
from callboard.store import (
    BUSY_TIMEOUT_SECONDS,
    Session,
    binding_guard,
    check_route_replacement,
    is_exact_opencode_route,
    join_participant,
    open_readonly,
    open_store,
    participant,
    participants_with_route,
    read_transaction,
    reclaim_binding_is_active,
    route_binding,
    route_conflict,
)

__all__ = [
    "JOIN_HINT",
    "AgentJoin",
    "RouteInventory",
    "VerifiedInventory",
    "caller_session",
    "configured_agent",
    "contact_inventory",
    "identity_source",
    "join_agent",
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
    "verified_inventory",
    "verified_routes",
    "whoami",
]

JOIN_HINT = "run: callboard join <handle>"
OPENCODE_HARNESS = "opencode"
NATIVE_CLAIM_HARNESSES = NATIVE_HARNESSES | frozenset({OPENCODE_HARNESS})


@dataclass(frozen=True)
class VerifiedInventory:
    routes: frozenset[str]
    configured: frozenset[str]


@dataclass(frozen=True)
class RouteInventory:
    listed: frozenset[str]
    configured: frozenset[str]
    exact_opencode_listed: frozenset[str]
    exact_opencode_conflicting: frozenset[str]
    complete: bool
    warnings: tuple[str, ...]


def _require_clean_ok(reply: Reply, name: str) -> dict[str, object]:
    if reply.exit_code != 0 and reply.payload.get("status") == "ok":
        raise CallboardError(
            f"bellhop {name} exited {reply.exit_code} despite an ok response",
            code="bellhop_failed",
        )
    return require_ok(reply, name)


def _bellhop(name: str, caller: Caller) -> dict[str, object]:
    return require_ok(call(caller, [name, "--json"]), name)


def _inventory_query(name: str, caller: Caller) -> dict[str, object]:
    flags = ["--read-only", "--no-probe"] if name == "sessions" else ["--read-only"]
    reply = call(caller, [name, "--json", *flags], worst=0)
    if reply.exit_code == USAGE_EXIT and error_code(reply.payload) == "usage":
        reply = call(caller, [name, "--json"], worst=0)
    try:
        return _require_clean_ok(reply, name)
    except CallboardError as error:
        if error.code in {"not_in_session", "identity_ambiguous"}:
            raise CallboardError(str(error), code="bellhop_failed") from error
        raise


def whoami(caller: Caller, *, strict_deadline: bool = False) -> BellhopSession:
    if strict_deadline:
        return parse_whoami(require_ok(call(caller, ["whoami", "--json"], worst=0), "whoami"))
    return parse_whoami(_bellhop("whoami", caller))


def join_whoami(
    caller: Caller, *, strict_deadline: bool = False
) -> tuple[BellhopSession, str | None]:
    reply = (
        call(caller, ["whoami", "--json"], worst=0)
        if strict_deadline
        else call(caller, ["whoami", "--json"])
    )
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
        and harness in NATIVE_CLAIM_HARNESSES
    )
    return session, harness if verified and isinstance(harness, str) else None


type ReclaimCheck = Callable[[Caller, str, str, BellhopSession, str], bool | None]


@dataclass(frozen=True)
class AgentJoin:
    session: BellhopSession
    claimant_harness: str | None
    caller: Caller
    config: Config
    now: str
    replace_route: str | None = None
    busy_timeout: float = BUSY_TIMEOUT_SECONDS
    check_reclaim: ReclaimCheck | None = None
    preserve_away: bool = False


def _read_join_binding(
    path: Path, handle: str, *, auto_reclaim: bool, busy_timeout: float
) -> tuple[tuple[ParticipantKind | None, str | None], bool, int | None, str | None]:
    try:
        readonly = open_readonly(path, busy_timeout=busy_timeout)
    except ValueError as error:
        raise CallboardError(
            f"cannot read store {path}: {error}", code="store_unavailable"
        ) from error
    if readonly is None:
        return (None, None), False, None, None
    with closing(readonly), read_transaction(readonly):
        binding = route_binding(readonly, handle)
        if not auto_reclaim:
            return binding, False, None, None
        active = reclaim_binding_is_active(readonly, handle)
        revision, provenance = binding_guard(readonly, handle)
        return binding, active, revision, provenance


def _refresh_route(path: Path, handle: str, *, busy_timeout: float) -> str | None:
    try:
        refreshed = open_readonly(path, busy_timeout=busy_timeout)
    except ValueError as error:
        raise CallboardError(
            f"cannot read store {path}: {error}", code="store_unavailable"
        ) from error
    if refreshed is None:
        return None
    with closing(refreshed):
        return route_binding(refreshed, handle)[1]


def join_agent(path: Path, handle: str, request: AgentJoin) -> JoinOutcome:
    opencode_session = (
        request.session.agent is None and _session_harness(request.session) == OPENCODE_HARNESS
    )
    verified_native = native_route(request.session, request.claimant_harness)
    if opencode_session and verified_native is None:
        raise CallboardError(
            "bellhop did not return a usable report for this unnamed opencode session",
            code="identity_not_found",
        )
    route = route_of(request.session)
    in_reclaim = handle in request.config.auto_reclaim_handles
    binding, active, revision, provenance = _read_join_binding(
        path, handle, auto_reclaim=in_reclaim, busy_timeout=request.busy_timeout
    )
    if binding[0] == "human":
        raise CallboardError(
            f"handle '{handle}' is taken by a human; pick another handle", code="handle_taken"
        )
    if binding[0] is None and handle in BROADCASTS:
        raise CallboardError(
            f"handle '{handle}' is reserved for @{handle} mentions; pick another handle",
            code="usage",
        )
    reclaim_route: str | None = None
    reclaim_revision: int | None = None
    eligible = (
        request.replace_route is None
        and in_reclaim
        and active
        and binding[0] == "agent"
        and binding[1] is not None
        and binding[1] != route
        and revision is not None
        and provenance == binding[1]
        and is_uuid_session_id(provenance)
        and request.claimant_harness in NATIVE_HARNESSES
    )
    if eligible and binding[1] is not None and request.claimant_harness is not None:
        check = request.check_reclaim or reclaimable
        if check(request.caller, handle, binding[1], request.session, request.claimant_harness):
            reclaim_route = binding[1]
            reclaim_revision = revision
        else:
            raise route_conflict(
                handle, route, _refresh_route(path, handle, busy_timeout=request.busy_timeout), None
            )
    check_route_replacement(handle, "agent", route, binding, reclaim_route or request.replace_route)
    with closing(open_store(path, busy_timeout=request.busy_timeout)) as conn:
        previous = participant(conn, handle, include_pruned=True)
        if previous is None and handle in BROADCASTS:
            raise CallboardError(
                f"handle '{handle}' is reserved for @{handle} mentions; pick another handle",
                code="usage",
            )
        checked = Session(
            session_routes(request.session),
            session_id=request.session.session_id,
            replace_route=request.replace_route,
            reclaim_route=reclaim_route,
            reclaim_revision=reclaim_revision,
            native_route=verified_native,
            opencode_session=opencode_session,
            preserve_away=request.preserve_away,
        )
        return join_participant(conn, handle, "agent", route, request.now, checked)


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


def route_inventory(caller: Caller) -> RouteInventory:
    listed: set[str] = set()
    configured: set[str] = set()
    exact_opencode_listed: set[str] = set()
    exact_opencode_conflicting: set[str] = set()
    warnings: list[str] = []
    session_ids: set[str] = set()
    sessions_clean = False
    agents_clean = False
    for name in ("sessions", "agents"):
        try:
            flags = ["--read-only", "--no-probe"] if name == "sessions" else ["--read-only"]
            reply = call(caller, [name, "--json", *flags])
            payload = _require_clean_ok(reply, name)
            incomplete = False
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
                incomplete = True
            if name == "sessions":
                sessions = parse_session_inventory(payload)
                counts = Counter(session.session_id for session in sessions)
                duplicate_ids = {session_id for session_id, count in counts.items() if count > 1}
                if duplicate_ids:
                    warnings.append("bellhop sessions returned duplicate session ids")
                    exact_opencode_conflicting.update(duplicate_ids)
                sessions_clean = not incomplete and not duplicate_ids
                unique_sessions = [
                    session for session in sessions if session.session_id not in duplicate_ids
                ]
                session_ids = {session.session_id for session in unique_sessions}
                listed.update(
                    route for session in unique_sessions for route in session_routes(session)
                )
                for session in unique_sessions:
                    if session.agent is None and session.reported_harness == OPENCODE_HARNESS:
                        exact_opencode_listed.add(session.session_id)
                    else:
                        exact_opencode_conflicting.add(session.session_id)
            else:
                configured.update(parse_configured_agents(payload))
                listed.update(listed_agent_bindings(payload, session_ids))
                claimed = claimed_agent_sessions(payload)
                exact_opencode_listed.difference_update(claimed)
                exact_opencode_conflicting.update(claimed)
                issues = agent_inventory_issues(payload)
                warnings.extend(issues)
                agents_clean = not incomplete and not issues
        except CallboardError as error:
            warnings.append(str(error))
    if not (sessions_clean and agents_clean):
        exact_opencode_listed.clear()
    return RouteInventory(
        listed=frozenset(listed),
        configured=frozenset(configured),
        exact_opencode_listed=frozenset(exact_opencode_listed),
        exact_opencode_conflicting=frozenset(exact_opencode_conflicting),
        complete=not warnings,
        warnings=tuple(warnings),
    )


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


def native_route(session: BellhopSession | None, harness: str | None) -> str | None:
    if session is None or harness is None or session.agent is not None:
        return None
    if harness in NATIVE_HARNESSES:
        return session.session_id if is_uuid_session_id(session.session_id) else None
    if harness == OPENCODE_HARNESS:
        return session.session_id if is_opencode_session_id(session.session_id) else None
    return None


def reclaimable(
    caller: Caller, handle: str, old_route: str, claimant: BellhopSession, harness: str
) -> bool | None:
    if (
        harness not in NATIVE_HARNESSES
        or claimant.agent is not None
        or not is_uuid_session_id(old_route)
        or not is_uuid_session_id(claimant.session_id)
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


def verified_inventory(caller: Caller) -> VerifiedInventory:
    sessions = parse_verified_session_inventory(_inventory_query("sessions", caller))
    session_ids = {session.session_id for session in sessions}
    agents = parse_verified_agent_inventory(_inventory_query("agents", caller))
    if set(agents.live_bindings.values()) - session_ids:
        refreshed = parse_verified_session_inventory(_inventory_query("sessions", caller))
        sessions.extend(refreshed)
        session_ids.update(session.session_id for session in refreshed)
    aliases = frozenset(
        name for name, session_id in agents.live_bindings.items() if session_id in session_ids
    )
    routes = (
        agents.protected
        | aliases
        | frozenset(route for session in sessions for route in session_routes(session))
    )
    return VerifiedInventory(routes=routes, configured=agents.configured)


def verified_routes(caller: Caller) -> frozenset[str]:
    return verified_inventory(caller).routes


def _live_sessions_reply(
    caller: Caller,
    *,
    session_id: str | None,
    title: str | None,
    cwd: str | None,
    probe: bool,
) -> tuple[Reply, list[LiveSession], list[str]]:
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
    if legacy:
        reply = call(caller, ["sessions", "--json"])
    payload = require_ok(reply, "sessions")
    warnings = warnings_of(payload)
    if legacy:
        warnings = [f"unfiltered bellhop sessions: {warning}" for warning in warnings]
    return reply, parse_live_sessions(payload), warnings


def live_sessions(
    caller: Caller,
    *,
    session_id: str | None,
    title: str | None,
    cwd: str | None,
    probe: bool,
) -> tuple[list[LiveSession], list[str]]:
    _, sessions, warnings = _live_sessions_reply(
        caller, session_id=session_id, title=title, cwd=cwd, probe=probe
    )
    return sessions, warnings


def running_routes(caller: Caller) -> tuple[RunningRoutes, list[str]]:
    reply, sessions, warnings = _live_sessions_reply(
        caller, session_id=None, title=None, cwd=None, probe=False
    )
    sessions_clean = True
    if reply.exit_code != 0:
        sessions_clean = False
        warnings = [
            *warnings,
            f"bellhop sessions exited {reply.exit_code} despite an ok response",
        ]
    try:
        parse_session_inventory(reply.payload)
    except CallboardError as error:
        sessions_clean = False
        if not str(error).startswith("incomplete bellhop sessions inventory;"):
            warnings = [*warnings, str(error)]
    running = {session.session_id for session in sessions}
    if len(running) != len(sessions):
        sessions_clean = False
        warnings = [*warnings, "bellhop sessions returned duplicate session ids"]
    routes = frozenset(route for session in sessions for route in session_routes(session))
    if not running:
        return RunningRoutes(routes), warnings
    try:
        agents_reply = call(caller, ["agents", "--json"])
        agents_payload = require_ok(agents_reply, "agents")
        _, bindings = parse_agent_inventory(agents_payload)
    except CallboardError as error:
        return RunningRoutes(routes), [*warnings, f"cannot list bellhop agents: {error}"]
    agents_clean = agents_reply.exit_code == 0
    if not agents_clean:
        warnings = [
            *warnings,
            f"bellhop agents exited {agents_reply.exit_code} despite an ok response",
        ]
    issues = agent_inventory_issues(agents_payload)
    if issues:
        warnings = [*warnings, *issues]
    exact_opencode = (
        frozenset(
            session.session_id
            for session in sessions
            if session.agent is None and session.harness == OPENCODE_HARNESS
        )
        - claimed_agent_sessions(agents_payload)
        if sessions_clean and agents_clean and not issues
        else frozenset()
    )
    aliases = frozenset(name for name, session_id in bindings.items() if session_id in running)
    return RunningRoutes(routes | aliases, exact_opencode), warnings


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


def _session_harness(session: BellhopSession) -> str | None:
    if isinstance(session, LiveSession):
        return session.harness
    return session.reported_harness


def _route_matches_session(
    session: BellhopSession,
    route: str,
    member: Participant,
    exact_opencode: Collection[str],
) -> bool:
    is_exact = member.handle in exact_opencode
    if session.agent is not None and route == session.agent:
        return not is_exact
    if _session_harness(session) == OPENCODE_HARNESS:
        return is_exact if session.agent is None else False
    return not is_exact


def participant_for_session(
    conn: sqlite3.Connection, session: BellhopSession
) -> Participant | None:
    def lookup(route: str) -> Sequence[Participant]:
        matches = participants_with_route(conn, route)
        if not matches or not is_opencode_session_id(route):
            return matches
        exact = {
            match.handle for match in matches if is_exact_opencode_route(conn, match.handle, route)
        }
        return [match for match in matches if _route_matches_session(session, route, match, exact)]

    return _participant_for(session, lookup)


def session_handles(
    sessions: Sequence[LiveSession],
    members: Sequence[Participant],
    *,
    exact_opencode: Collection[str] = frozenset(),
) -> tuple[dict[str, str], list[str]]:
    by_route: dict[str, list[Participant]] = defaultdict(list)
    for participant_row in members:
        if participant_row.route is not None:
            by_route[participant_row.route].append(participant_row)
    handles: dict[str, str] = {}
    warnings: list[str] = []
    for session in sessions:

        def lookup(route: str, current: LiveSession = session) -> Sequence[Participant]:
            return [
                match
                for match in by_route.get(route, ())
                if not is_opencode_session_id(route)
                or _route_matches_session(current, route, match, exact_opencode)
            ]

        try:
            member = _participant_for(session, lookup)
        except CallboardError as error:
            warnings.append(f"{session.session_id}: {error}")
        else:
            if member is not None:
                handles[session.session_id] = member.handle
    return handles, warnings


def identity_source(as_handle: str | None, env: Mapping[str, str]) -> str:
    if as_handle is not None:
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
    if as_handle is not None:
        return _explicit(conn, as_handle, "--as")
    if caller.env.get("CALLBOARD_AS"):
        return _explicit(conn, caller.env["CALLBOARD_AS"], "CALLBOARD_AS")
    found = participant_for_session(conn, caller_session(caller, strict_deadline=strict_deadline))
    if found is None:
        raise CallboardError(
            f"this session has not joined callboard; {JOIN_HINT}", code="identity_not_found"
        )
    return found
