import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Literal, cast, get_args

from callboard.codes import HLS_UNAVAILABLE_EXIT, NOT_FOUND_EXIT
from callboard.errors import CallboardError
from callboard.models import (
    BellhopMessage,
    BellhopSession,
    ConfiguredAgent,
    LiveSession,
    PingState,
)
from callboard.text import shortened

STATES: frozenset[str] = frozenset(get_args(PingState.__value__))

POLL_SECONDS = 0.1
COMMAND_SECONDS = 10.0
TEXT_LIMIT = 300
NATIVE_HARNESSES = frozenset({"claude", "codex", "pi", "antigravity"})
SETTLED_DETAIL = "settled before delivery"

type Arrival = Literal["arrived", "settled", "unproven"]


class BellhopNotStarted(CallboardError):
    pass


class _SpawnError(Exception):
    def __init__(self, cause: OSError) -> None:
        super().__init__(cause)
        self.cause = cause


class BellhopTimeout(CallboardError):
    pass


class BellhopDeadlineExpired(CallboardError):
    pass


@dataclass(frozen=True)
class AgentInventory:
    protected: frozenset[str]
    configured: frozenset[str]
    live_bindings: dict[str, str]


@dataclass(frozen=True)
class Reply:
    exit_code: int
    payload: dict[str, object]


@dataclass(frozen=True)
class Caller:
    command: tuple[str, ...]
    env: Mapping[str, str] = field(repr=False)
    deadline: float
    budget: float


def caller_for(
    command: Sequence[str],
    env: Mapping[str, str],
    budget: float,
    now: Callable[[], float] = time.monotonic,
) -> Caller:
    return Caller(tuple(command), env, now() + budget, budget)


def resumed(caller: Caller, paused_at: float, now: Callable[[], float] = time.monotonic) -> Caller:
    return replace(caller, deadline=caller.deadline + (now() - paused_at))


def executable(command: Sequence[str], env: Mapping[str, str]) -> str:
    first = command[0]
    if "/" in first:
        return first
    found = shutil.which(first, path=env.get("PATH", os.defpath))
    if found is None:
        raise BellhopNotStarted(f"{first} not found on PATH", code="bellhop_failed")
    return found


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _wait(
    process: subprocess.Popen[bytes],
    data: bytes | None,
    timeout: float,
    cancel: threading.Event | None,
) -> tuple[bytes, bytes]:
    end = time.monotonic() + max(timeout, 0.001)
    first = data
    while True:
        try:
            return process.communicate(
                first, timeout=max(min(POLL_SECONDS, end - time.monotonic()), 0.001)
            )
        except subprocess.TimeoutExpired:
            first = None
            if time.monotonic() >= end:
                raise
            if cancel is not None and cancel.is_set():
                raise CallboardError("cancelled", code="interrupted") from None


def _exchange(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    stdin: str | None,
    cancel: threading.Event | None,
) -> tuple[int, bytes, bytes]:
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
            start_new_session=True,
        )
    except OSError as error:
        raise _SpawnError(error) from error
    with process:
        try:
            stdout, stderr = _wait(
                process, None if stdin is None else stdin.encode(), timeout, cancel
            )
        except BaseException:
            _kill_group(process)
            raise
        return process.returncode, stdout, stderr


def _last_line(raw: bytes) -> str:
    lines = [line for line in raw.decode(errors="replace").splitlines() if line.strip()]
    return f": {shortened(lines[-1].strip(), TEXT_LIMIT)}" if lines else ""


def run(
    command: Sequence[str],
    arguments: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    stdin: str | None = None,
    cancel: threading.Event | None = None,
) -> Reply:
    name = f"bellhop {arguments[0]}"
    found = executable(command, env)
    try:
        returncode, raw, errors = _exchange(
            [found, *command[1:], *arguments], env, timeout, stdin, cancel
        )
        text = raw.decode()
    except _SpawnError as error:
        raise BellhopNotStarted(
            f"cannot run {name}: {error.cause}", code="bellhop_failed"
        ) from error.cause
    except subprocess.TimeoutExpired as error:
        raise BellhopTimeout(
            f"{name} timed out after {timeout:.1f}s", code="bellhop_failed"
        ) from error
    except OSError as error:
        raise CallboardError(f"{name} failed: {error}", code="bellhop_failed") from error
    except UnicodeDecodeError as error:
        raise CallboardError(
            f"{name} printed output that is not UTF-8", code="bellhop_failed"
        ) from error
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        payload = None
    if (
        not isinstance(payload, dict)
        or isinstance(payload.get("schema_version"), bool)
        or not isinstance(payload.get("schema_version"), int)
        or payload.get("schema_version") != 1
    ):
        raise CallboardError(
            f"{name} printed no schema_version 1 JSON (exit {returncode}){_last_line(errors)}",
            code="bellhop_failed",
        )
    return Reply(returncode, payload)


def call(
    caller: Caller,
    arguments: Sequence[str],
    stdin: str | None = None,
    now: Callable[[], float] = time.monotonic,
    cancel: threading.Event | None = None,
    worst: float = COMMAND_SECONDS,
) -> Reply:
    remaining = caller.deadline - now()
    if remaining <= 0:
        raise BellhopDeadlineExpired(
            f"bellhop {arguments[0]}: no time left before the deadline", code="bellhop_failed"
        )
    limit = max(remaining, min(worst, caller.budget))
    return run(caller.command, arguments, caller.env, limit, stdin, cancel)


def error_code(payload: Mapping[str, object]) -> str | None:
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def error_message(payload: Mapping[str, object]) -> str:
    error = payload.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    return shortened(message, TEXT_LIMIT) if isinstance(message, str) else "no message"


def _candidates(payload: Mapping[str, object]) -> bool:
    error = payload.get("error")
    found = error.get("candidates") if isinstance(error, dict) else None
    return isinstance(found, list) and bool(found)


def require_ok(reply: Reply, name: str) -> dict[str, object]:
    if reply.payload.get("status") == "ok":
        return reply.payload
    message = f"bellhop {name}: {error_message(reply.payload)}"
    if reply.exit_code == NOT_FOUND_EXIT and _candidates(reply.payload):
        raise CallboardError(message, code="identity_ambiguous")
    if reply.exit_code == NOT_FOUND_EXIT:
        raise CallboardError(message, code="not_in_session")
    if reply.exit_code == HLS_UNAVAILABLE_EXIT:
        raise CallboardError(message, code="hls_unavailable")
    raise CallboardError(message, code="bellhop_failed")


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def warnings_of(payload: Mapping[str, object]) -> list[str]:
    found = payload.get("warnings")
    items = found if isinstance(found, list) else []
    return [shortened(item, TEXT_LIMIT) for item in items if isinstance(item, str)]


def parse_whoami(payload: Mapping[str, object]) -> BellhopSession:
    session = payload.get("session")
    if not isinstance(session, dict) or not isinstance(session.get("session_id"), str):
        raise CallboardError("bellhop whoami returned no session", code="bellhop_failed")
    return BellhopSession(
        session_id=session["session_id"],
        agent=_text(session.get("agent")),
        reported_harness=_text(session.get("harness")),
    )


def _entries(payload: Mapping[str, object], key: str, name: str) -> list[dict[str, object]]:
    found = payload.get(key)
    if not isinstance(found, list):
        raise CallboardError(f"bellhop {name} returned no {key}", code="bellhop_failed")
    return [entry for entry in found if isinstance(entry, dict)]


def parse_sessions(payload: Mapping[str, object]) -> frozenset[str]:
    return frozenset(
        value
        for entry in _entries(payload, "sessions", "sessions")
        for value in (entry.get("session_id"), entry.get("agent"))
        if isinstance(value, str)
    )


def _live_session(entry: Mapping[str, object]) -> LiveSession:
    identifier, harness, reachable = (
        entry.get(key) for key in ("session_id", "harness", "reachable")
    )
    if not isinstance(identifier, str) or not identifier or not isinstance(harness, str):
        raise CallboardError("bellhop sessions returned an invalid session", code="bellhop_failed")
    if not isinstance(reachable, bool):
        raise CallboardError("bellhop sessions returned no reachability", code="bellhop_failed")
    checked = entry.get("reachability_checked")
    if not isinstance(checked, bool):
        checked = reachable or "reason" not in entry or entry["reason"] is not None
    return LiveSession(
        identifier,
        _text(entry.get("agent")),
        harness,
        _text(entry.get("title")),
        _text(entry.get("cwd")),
        reachable,
        checked,
    )


def parse_live_sessions(payload: Mapping[str, object]) -> list[LiveSession]:
    return [_live_session(entry) for entry in _entries(payload, "sessions", "sessions")]


def parse_agents(payload: Mapping[str, object]) -> frozenset[str]:
    return frozenset(
        name
        for entry in _entries(payload, "agents", "agents")
        if isinstance(name := entry.get("agent"), str)
    )


def _session_probe_warning(warning: str) -> bool:
    return warning.startswith("stopped checking routes after ") or (
        warning.startswith("cannot reach ") and " sessions: " in warning
    )


def _inventory_rows(payload: Mapping[str, object], name: str) -> list[dict[str, object]]:
    warnings = payload.get("warnings")
    if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
        raise CallboardError(f"bellhop {name} returned invalid warnings", code="bellhop_failed")
    for warning in warnings:
        if warning.startswith("cannot start the drainer: "):
            continue
        if name == "sessions" and _session_probe_warning(warning):
            continue
        detail = shortened(warning, TEXT_LIMIT)
        raise CallboardError(
            f"incomplete bellhop {name} inventory; {detail}", code="bellhop_failed"
        )
    rows = payload.get(name)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise CallboardError(f"bellhop {name} returned an invalid inventory", code="bellhop_failed")
    return cast("list[dict[str, object]]", rows)


def parse_session_inventory(payload: Mapping[str, object]) -> list[BellhopSession]:
    sessions: list[BellhopSession] = []
    for row in _inventory_rows(payload, "sessions"):
        session_id, agent = row.get("session_id"), row.get("agent")
        if (
            "agent" not in row
            or not isinstance(session_id, str)
            or not session_id
            or (agent is not None and (not isinstance(agent, str) or not agent))
        ):
            raise CallboardError(
                "bellhop sessions returned an invalid session", code="bellhop_failed"
            )
        sessions.append(
            BellhopSession(session_id, agent, reported_harness=_text(row.get("harness")))
        )
    return sessions


def parse_verified_session_inventory(payload: Mapping[str, object]) -> list[BellhopSession]:
    sessions = parse_session_inventory(payload)
    ids = [session.session_id for session in sessions]
    if len(ids) != len(set(ids)):
        raise CallboardError(
            "bellhop sessions returned duplicate session ids", code="bellhop_failed"
        )
    return sessions


def reclaim_session_harnesses(payload: Mapping[str, object]) -> dict[str, str]:
    sessions = parse_session_inventory(payload)
    rows = _inventory_rows(payload, "sessions")
    harnesses: dict[str, str] = {}
    for session, row in zip(sessions, rows, strict=True):
        harness = row.get("harness")
        if not isinstance(harness, str) or not harness or harness != harness.strip():
            raise CallboardError(
                "bellhop sessions returned an invalid harness", code="bellhop_failed"
            )
        harnesses[session.session_id] = harness
    return harnesses


def parse_agent_inventory(payload: Mapping[str, object]) -> tuple[frozenset[str], dict[str, str]]:
    protected: set[str] = set()
    live_bindings: dict[str, str] = {}
    for row in _inventory_rows(payload, "agents"):
        name, configured, binding = row.get("agent"), row.get("configured"), row.get("binding")
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(configured, bool)
            or "binding" not in row
        ):
            raise CallboardError("bellhop agents returned an invalid agent", code="bellhop_failed")
        if configured:
            protected.add(name)
        if binding is None:
            continue
        if not isinstance(binding, dict) or binding.get("state") not in (
            "starting",
            "live",
            "failed",
        ):
            raise CallboardError(
                "bellhop agents returned an invalid binding", code="bellhop_failed"
            )
        if binding["state"] == "starting":
            protected.add(name)
        if binding["state"] == "live":
            session_id = binding.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise CallboardError(
                    "bellhop agents returned an invalid session", code="bellhop_failed"
                )
            live_bindings[name] = session_id
    return frozenset(protected), live_bindings


def parse_configured_agents(payload: Mapping[str, object]) -> frozenset[str]:
    parse_agent_inventory(payload)
    return frozenset(
        str(row["agent"]) for row in _inventory_rows(payload, "agents") if row["configured"]
    )


def parse_verified_agent_inventory(payload: Mapping[str, object]) -> AgentInventory:
    protected: set[str] = set()
    configured: set[str] = set()
    live_bindings: dict[str, str] = {}
    seen: set[str] = set()
    for row in _inventory_rows(payload, "agents"):
        name, is_configured, binding = row.get("agent"), row.get("configured"), row.get("binding")
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(is_configured, bool)
            or "binding" not in row
        ):
            raise CallboardError("bellhop agents returned an invalid agent", code="bellhop_failed")
        if name in seen:
            raise CallboardError("bellhop agents returned duplicate names", code="bellhop_failed")
        seen.add(name)
        if is_configured:
            configured.add(name)
            protected.add(name)
        if binding is None:
            if not is_configured:
                raise CallboardError(
                    "bellhop agents returned an unconfigured agent without a binding",
                    code="bellhop_failed",
                )
            continue
        if not isinstance(binding, dict) or binding.get("state") not in (
            "starting",
            "live",
            "failed",
        ):
            raise CallboardError(
                "bellhop agents returned an invalid binding", code="bellhop_failed"
            )
        if "session_id" not in binding:
            raise CallboardError(
                "bellhop agents returned a binding without session_id", code="bellhop_failed"
            )
        session_id = binding["session_id"]
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise CallboardError(
                "bellhop agents returned an invalid session", code="bellhop_failed"
            )
        state = binding["state"]
        if state == "starting":
            protected.add(name)
            if isinstance(session_id, str):
                protected.add(session_id)
        elif state == "live":
            if not isinstance(session_id, str):
                raise CallboardError(
                    "bellhop agents returned an invalid session", code="bellhop_failed"
                )
            live_bindings[name] = session_id
    return AgentInventory(frozenset(protected), frozenset(configured), live_bindings)


def parse_configured_agent(payload: Mapping[str, object], name: str) -> ConfiguredAgent | None:
    if payload.get("warnings") != []:
        raise CallboardError("incomplete bellhop agents inventory", code="bellhop_failed")
    parse_agent_inventory(payload)
    names: set[str] = set()
    by_session: dict[str, list[str]] = {}
    matched_session: str | None = None
    matched = False
    for row in _inventory_rows(payload, "agents"):
        agent = str(row["agent"])
        if agent in names:
            raise CallboardError("duplicate bellhop agent", code="bellhop_failed")
        names.add(agent)
        harness = row.get("harness")
        if harness is not None and (not isinstance(harness, str) or not harness):
            raise CallboardError(
                "bellhop agents returned an invalid harness", code="bellhop_failed"
            )
        binding = row["binding"]
        if binding is None and row["configured"] is False:
            raise CallboardError("unconfigured agent has no binding", code="bellhop_failed")
        session_id: str | None = None
        if binding is not None:
            if not isinstance(binding, dict) or "session_id" not in binding:
                raise CallboardError("bellhop binding has no session_id", code="bellhop_failed")
            raw_session = binding.get("session_id")
            if raw_session is not None and (not isinstance(raw_session, str) or not raw_session):
                raise CallboardError("invalid configured session", code="bellhop_failed")
            session_id = raw_session
            if session_id is not None:
                by_session.setdefault(session_id, []).append(agent)
        if agent == name and row["configured"] is True:
            matched = True
            matched_session = session_id
    if not matched:
        return None
    aliases = (
        tuple(sorted(alias for alias in by_session.get(matched_session, ()) if alias != name))
        if matched_session is not None
        else ()
    )
    return ConfiguredAgent(name, matched_session, aliases)


def has_unconfigured_unbound_agent(payload: Mapping[str, object]) -> bool:
    return any(
        row.get("configured") is False and row.get("binding") is None
        for row in _inventory_rows(payload, "agents")
    )


def agent_inventory_issues(payload: Mapping[str, object]) -> list[str]:
    rows = _inventory_rows(payload, "agents")
    names = [row.get("agent") for row in rows]
    issues: list[str] = []
    if has_unconfigured_unbound_agent(payload):
        issues.append("bellhop agents returned an unconfigured agent without a binding")
    if len(names) != len(set(names)):
        issues.append("bellhop agents returned duplicate names")
    if any(
        isinstance(binding := row.get("binding"), dict) and "session_id" not in binding
        for row in rows
    ):
        issues.append("bellhop agents returned a binding without session_id")
    if any(
        isinstance(binding := row.get("binding"), dict)
        and (session_id := binding.get("session_id")) is not None
        and (not isinstance(session_id, str) or not session_id)
        for row in rows
    ):
        issues.append("bellhop agents returned an invalid session")
    return issues


def listed_agent_bindings(payload: Mapping[str, object], session_ids: set[str]) -> set[str]:
    return {
        str(row["agent"])
        for row in _inventory_rows(payload, "agents")
        if isinstance(binding := row.get("binding"), dict)
        and binding.get("state") == "live"
        and binding.get("session_id") in session_ids
    }


def claimed_agent_sessions(payload: Mapping[str, object]) -> set[str]:
    return {
        session_id
        for row in _inventory_rows(payload, "agents")
        if isinstance(binding := row.get("binding"), dict)
        and binding.get("state") == "live"
        and isinstance(session_id := binding.get("session_id"), str)
        and bool(session_id)
    }


def reclaim_agent_inventory(
    payload: Mapping[str, object],
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    parse_agent_inventory(payload)
    if has_unconfigured_unbound_agent(payload):
        raise CallboardError("unconfigured agent has no binding", code="bellhop_failed")
    found: set[str] = set()
    names: set[str] = set()
    configured: set[str] = set()
    for row in _inventory_rows(payload, "agents"):
        name = str(row["agent"])
        if name in names:
            raise CallboardError("duplicate bellhop agent", code="bellhop_failed")
        names.add(name)
        if row["configured"]:
            configured.add(name)
        binding = row["binding"]
        if binding is None:
            continue
        if not isinstance(binding, dict):
            raise CallboardError("invalid configured binding", code="bellhop_failed")
        if "session_id" not in binding:
            raise CallboardError("bellhop binding has no session_id", code="bellhop_failed")
        session_id = binding.get("session_id")
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id:
                raise CallboardError("invalid configured session", code="bellhop_failed")
            found.add(session_id)
        elif binding.get("state") == "starting":
            raise CallboardError("configured session is starting", code="bellhop_failed")
    return frozenset(names), frozenset(configured), frozenset(found)


def _detail(value: object) -> str | None:
    return value if value is None or isinstance(value, str) else json.dumps(value)


def parse_message(value: object) -> BellhopMessage | None:
    if not isinstance(value, dict):
        return None
    identifier, state = value.get("id"), value.get("state")
    if not isinstance(identifier, str) or not isinstance(state, str) or state not in STATES:
        return None
    return BellhopMessage(
        identifier,
        cast("PingState", state),
        _text(value.get("urgency")),
        _detail(value.get("detail")),
    )


def arrival(message: BellhopMessage) -> Arrival:
    if message.state == "confirmed":
        return "arrived"
    if message.state != "read":
        return "unproven"
    if message.detail == SETTLED_DETAIL:
        return "settled"
    return "arrived" if message.detail is None else "unproven"


def parse_status(payload: Mapping[str, object], name: str = "status") -> dict[str, BellhopMessage]:
    parsed = [parse_message(entry) for entry in _entries(payload, "messages", name)]
    return {message.id: message for message in parsed if message is not None}
