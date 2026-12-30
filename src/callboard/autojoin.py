import json
import os
import re
import select
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from itertools import chain, count
from pathlib import Path
from typing import Literal

from callboard.bellhop_client import (
    BellhopDeadlineExpired,
    BellhopNotStarted,
    BellhopTimeout,
    Caller,
)
from callboard.config import AutojoinConfig, AutojoinHarness, AutojoinSkipRule, Config
from callboard.errors import CallboardError
from callboard.groups import MembershipRequest, change_group, start_group
from callboard.identity import (
    AgentJoin,
    join_agent,
    join_whoami,
    participant_for_session,
)
from callboard.mentions import BROADCASTS
from callboard.models import Away, BellhopSession, NewGroup, Participant, Runtime
from callboard.paths import store_path
from callboard.ping import refresh
from callboard.refs import NAME_LIMIT
from callboard.store import (
    BUSY_TIMEOUT_SECONDS,
    MIGRATIONS,
    away_of,
    end_away,
    open_readonly,
    open_store,
    participants,
    read_transaction,
    record_agent_activity,
    schema_version,
)

STDIN_READ_TIMEOUT = 1.0
STDIN_IDLE_GRACE = 0.05
MAX_HOOK_STDIN_BYTES = 1_048_576
MIN_BUSY_TIMEOUT = 0.05
POST_BACK_BUSY_TIMEOUT = 0.5
DEFAULT_SKIP_NOTE = "Startup autojoin skipped by configuration."
AWAY_PRESERVED_NOTE = " It remains marked away; run `callboard back` when you want all rings again."
DISCOVERY_RETRY_CODES = frozenset({"not_in_session", "hls_unavailable"})

type AutojoinOutcome = Literal[
    "joined",
    "already_joined",
    "skipped",
    "not_in_session",
    "conflict",
    "failed",
]
type GroupOutcome = Literal["joined", "created", "closed", "failed"]


@dataclass(frozen=True)
class AutojoinGroup:
    name: str
    conversation: str
    status: GroupOutcome


@dataclass(frozen=True)
class AutojoinResult:
    outcome: AutojoinOutcome
    handle: str | None
    route: str | None
    existing: bool
    away_ended: bool
    group: AutojoinGroup | None
    reason: str | None
    note: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckoutLookup:
    checkout: Path | None
    origin: str | None
    timed_out: bool = False


@dataclass(frozen=True)
class AutojoinOptions:
    harness: AutojoinHarness = "plain"
    cwd: str | None = None
    join_group: bool | None = None
    end_away: bool | None = None
    wait_seconds: float | None = None
    timeout: float | None = None


@dataclass(frozen=True)
class AutojoinDeps:
    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    checkout_of: Callable[[Path, float, Callable[[], float]], CheckoutLookup] | None = None


@dataclass(frozen=True)
class _Context:
    path: Path
    config: Config
    env: Mapping[str, str]
    now_stamp: str
    deadline: float
    now: Callable[[], float]

    def remaining(self) -> float:
        return self.deadline - self.now()

    def bellhop(self) -> Caller:
        return _bellhop_caller(self.config, self.env, self.deadline, self.now)

    def busy_timeout(self) -> float:
        return _busy_timeout(self.deadline, self.now)


@dataclass(frozen=True)
class _JoinTarget:
    base: str
    group_project: str | None


def sanitize(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]", "-", name.lower()).lstrip("-_")
    return cleaned[:NAME_LIMIT]


def repo_name(origin: str | None, checkout: Path) -> str:
    if origin:
        last = origin.rstrip("/").replace(":", "/").rsplit("/", 1)[-1]
        derived = sanitize(last.removesuffix(".git"))
        if derived:
            return derived
    return sanitize(re.sub(r"\d+$", "", checkout.name) or checkout.name)


def default_handle(project: str, checkout: Path) -> str:
    digits = re.search(r"\d+$", checkout.name)
    suffix = digits.group(0) if digits else ""
    if len(suffix) >= NAME_LIMIT:
        return suffix[:NAME_LIMIT]
    return f"{project[: NAME_LIMIT - len(suffix)]}{suffix}"


def suffixed_handles(base: str, taken: Collection[str]) -> Iterator[str]:
    for number in count(2):
        suffix = f"-{number}"
        candidate = f"{base[: NAME_LIMIT - len(suffix)]}{suffix}"
        if candidate not in taken and candidate not in BROADCASTS:
            yield candidate


def parse_hook_input(raw: str) -> dict[str, object]:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve_cwd(
    explicit: str | None,
    hook_data: Mapping[str, object],
    fallback: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    base = Path(fallback if fallback is not None else os.getcwd())
    raw: str | None = None
    if explicit is not None and explicit.strip():
        raw = explicit
    else:
        hook_cwd = hook_data.get("cwd")
        if isinstance(hook_cwd, str) and hook_cwd.strip():
            raw = hook_cwd
    if raw is None:
        return Path(os.path.normpath(str(base.resolve() if not base.is_absolute() else base)))
    expanded = _expand_path(raw, env if env is not None else os.environ)
    combined = expanded if expanded.is_absolute() else base / expanded
    return Path(os.path.normpath(str(combined)))


def hook_env(
    harness: AutojoinHarness, hook_data: Mapping[str, object], env: Mapping[str, str]
) -> dict[str, str]:
    conversation = hook_data.get("conversationId")
    if (
        harness != "antigravity"
        or not isinstance(conversation, str)
        or not conversation
        or env.get("ANTIGRAVITY_CONVERSATION_ID")
    ):
        return dict(env)
    return {**env, "ANTIGRAVITY_CONVERSATION_ID": conversation}


def format_hook_output(note: str, harness: AutojoinHarness) -> str:
    text = f"Callboard: {note}"
    if harness == "cursor":
        return json.dumps({"additional_context": text})
    if harness in ("claude", "codex"):
        return json.dumps(
            {
                "systemMessage": text,
                "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text},
            }
        )
    if harness == "antigravity":
        return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]})
    return text


def _expand_path(raw: str, env: Mapping[str, str]) -> Path:
    if raw == "~":
        return Path(env.get("HOME") or Path.home())
    if raw.startswith("~/"):
        return Path(env.get("HOME") or Path.home()) / raw[2:]
    return Path(raw)


def _path_within(candidate: Path, ancestor: Path) -> bool:
    norm_candidate = Path(os.path.normpath(str(candidate)))
    norm_ancestor = Path(os.path.normpath(str(ancestor)))
    if norm_candidate.is_relative_to(norm_ancestor):
        return True
    with suppress(OSError):
        return norm_candidate.resolve().is_relative_to(norm_ancestor.resolve())
    return False


def group_excluded(checkout: Path, config: AutojoinConfig, env: Mapping[str, str]) -> bool:
    return any(
        _path_within(checkout, _expand_path(excluded, env))
        for excluded in config.exclude_group_paths
    )


def _rule_matches(
    rule: AutojoinSkipRule, harness: AutojoinHarness, cwd: Path, env: Mapping[str, str]
) -> bool:
    if rule.harnesses and harness not in rule.harnesses:
        return False
    if rule.env is not None:
        actual = env.get(rule.env)
        if rule.env_value is not None:
            if actual != rule.env_value:
                return False
        elif not actual:
            return False
    if rule.cwd_name_regex is not None and re.fullmatch(rule.cwd_name_regex, cwd.name) is None:
        return False
    return not rule.cwd_paths or any(
        _path_within(cwd, _expand_path(path, env)) for path in rule.cwd_paths
    )


def match_skip_rule(
    config: AutojoinConfig, harness: AutojoinHarness, cwd: Path, env: Mapping[str, str]
) -> AutojoinSkipRule | None:
    return next((rule for rule in config.skip if _rule_matches(rule, harness, cwd, env)), None)


def _is_complete_json_object(buffer: bytes) -> bool:
    try:
        parsed = json.loads(buffer.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    return isinstance(parsed, dict)


def read_bounded_stdin(
    runtime: Runtime,
    deadline: float,
    now: Callable[[], float] = time.monotonic,
) -> str:
    if (
        getattr(runtime.stdin, "__name__", None) != "read_stdin"
        or getattr(runtime.stdin, "__module__", None) != "callboard.cli"
    ):
        try:
            return runtime.stdin()
        except UnicodeDecodeError:
            return ""
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    try:
        fd = sys.stdin.fileno()
    except (OSError, ValueError):
        try:
            return runtime.stdin()
        except UnicodeDecodeError:
            return ""
    stdin_deadline = min(deadline, now() + STDIN_READ_TIMEOUT)
    chunks = bytearray()
    while len(chunks) < MAX_HOOK_STDIN_BYTES:
        remaining = stdin_deadline - now()
        if remaining <= 0:
            break
        wait = min(remaining, STDIN_IDLE_GRACE) if chunks else remaining
        try:
            readable, _, _ = select.select([fd], [], [], max(wait, 0.0))
        except (OSError, ValueError):
            break
        if not readable:
            if chunks and _is_complete_json_object(bytes(chunks)):
                break
            if now() >= stdin_deadline:
                break
            continue
        try:
            piece = os.read(fd, min(65536, MAX_HOOK_STDIN_BYTES - len(chunks)))
        except OSError:
            break
        if not piece:
            break
        chunks.extend(piece)
    return bytes(chunks).decode("utf-8", errors="replace")


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _run_git(
    args: Sequence[str], cwd: Path, timeout: float, env: Mapping[str, str] | None = None
) -> tuple[str | None, bool]:
    if timeout <= 0:
        return None, True
    try:
        process = subprocess.Popen(
            ["git", "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env) if env is not None else None,
            start_new_session=True,
        )
    except OSError:
        return None, False
    with process:
        try:
            stdout, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            return None, True
        except BaseException:
            _kill_group(process)
            raise
        if process.returncode != 0:
            return None, False
        return stdout.decode("utf-8", errors="replace").strip() or None, False


def checkout_of(
    cwd: Path,
    deadline: float,
    now: Callable[[], float] = time.monotonic,
    env: Mapping[str, str] | None = None,
) -> CheckoutLookup:
    top, timed_out = _run_git(["rev-parse", "--show-toplevel"], cwd, deadline - now(), env)
    if timed_out:
        return CheckoutLookup(None, None, timed_out=True)
    if top is None:
        return CheckoutLookup(None, None)
    origin, origin_timed_out = _run_git(["remote", "get-url", "origin"], cwd, deadline - now(), env)
    if origin_timed_out:
        return CheckoutLookup(Path(top), None, timed_out=True)
    return CheckoutLookup(Path(top), origin)


def _bellhop_caller(
    config: Config, env: Mapping[str, str], deadline: float, now: Callable[[], float]
) -> Caller:
    _ = now
    return Caller(config.ping_command, env, deadline, 0.0)


def _busy_timeout(deadline: float, now: Callable[[], float]) -> float:
    return max(min(deadline - now(), BUSY_TIMEOUT_SECONDS), MIN_BUSY_TIMEOUT)


def _set_busy_timeout(conn: sqlite3.Connection, timeout: float) -> None:
    conn.execute(f"PRAGMA busy_timeout = {max(int(timeout * 1000), 1)}")


def _discover_session(
    config: Config,
    env: Mapping[str, str],
    wait_seconds: float,
    deadline: float,
    deps: AutojoinDeps,
) -> tuple[BellhopSession, str | None] | CallboardError:
    now, sleep = deps.now, deps.sleep
    retry_until = min(deadline, now() + wait_seconds)
    last_error: CallboardError | None = None
    while True:
        current_time = now()
        if deadline - current_time <= 0:
            return last_error or CallboardError("bellhop whoami timed out", code="bellhop_failed")
        if wait_seconds > 0:
            if retry_until - current_time <= 0 and last_error is not None:
                return last_error
            attempt_deadline = min(deadline, retry_until)
        else:
            attempt_deadline = deadline
        caller = _bellhop_caller(config, env, attempt_deadline, now)
        try:
            return join_whoami(caller, strict_deadline=True)
        except CallboardError as error:
            last_error = error
            if isinstance(error, BellhopNotStarted) or error.code == "identity_ambiguous":
                return error
            retryable = error.code in DISCOVERY_RETRY_CODES or isinstance(
                error, (BellhopTimeout, BellhopDeadlineExpired)
            )
            left = retry_until - now()
            if not retryable or left <= 0:
                return error
            sleep(min(config.autojoin.poll_interval, left))


def _store_snapshot(
    ctx: _Context, session: BellhopSession
) -> tuple[list[Participant], Participant | None, dict[str, Away]]:
    if ctx.remaining() <= 0:
        raise CallboardError("store read timed out", code="store_unavailable")
    readonly = open_readonly(ctx.path, busy_timeout=ctx.busy_timeout())
    if readonly is None:
        return [], None, {}
    try:
        version = schema_version(readonly)
    except sqlite3.Error as error:
        readonly.close()
        raise CallboardError(
            f"cannot read store {ctx.path}: {error}", code="store_unavailable"
        ) from error
    if version < len(MIGRATIONS):
        readonly.close()
        if ctx.remaining() <= 0:
            raise CallboardError("store migration timed out", code="store_unavailable")
        with closing(open_store(ctx.path, busy_timeout=ctx.busy_timeout())) as conn:
            with read_transaction(conn):
                members = participants(conn)
                current = participant_for_session(conn, session)
                absent = away_of(conn, [current.handle], ctx.now_stamp) if current else {}
            return members, current, absent
    with closing(readonly), read_transaction(readonly):
        members = participants(readonly)
        current = participant_for_session(readonly, session)
        absent = away_of(readonly, [current.handle], ctx.now_stamp) if current else {}
    return members, current, absent


def _return_from_away(ctx: _Context, current: Participant) -> AutojoinResult:
    if ctx.remaining() <= 0:
        return AutojoinResult(
            outcome="already_joined",
            handle=current.handle,
            route=current.route,
            existing=True,
            away_ended=False,
            group=None,
            reason=None,
            note=(
                f"This session is on callboard as `{current.handle}`."
                " It is marked away and `callboard back` timed out; run `callboard back` yourself."
            ),
            warnings=("ending away timed out",),
        )
    away_ended = False
    refresh_warnings: list[str] = []
    try:
        with closing(open_store(ctx.path, busy_timeout=ctx.busy_timeout())) as conn:
            ended = end_away(conn, current.handle, ctx.now_stamp)
            away_ended = ended is not None
            try:
                if ctx.remaining() > 0:
                    _set_busy_timeout(conn, ctx.busy_timeout())
                    record_agent_activity(conn, current.handle, ctx.now_stamp)
                if ctx.remaining() > 0:
                    _set_busy_timeout(conn, min(ctx.busy_timeout(), POST_BACK_BUSY_TIMEOUT))
                    refresh_warnings = refresh(
                        conn, "recipient", current.handle, ctx.bellhop(), ctx.now_stamp
                    )
            except (CallboardError, sqlite3.Error) as post_error:
                refresh_warnings.append(f"post-back refresh failed: {post_error}")
    except (CallboardError, sqlite3.Error) as error:
        if not away_ended:
            return AutojoinResult(
                outcome="already_joined",
                handle=current.handle,
                route=current.route,
                existing=True,
                away_ended=False,
                group=None,
                reason=None,
                note=(
                    f"This session is on callboard as `{current.handle}`."
                    f" It is marked away and `callboard back` failed ({error});"
                    " run `callboard back` yourself."
                ),
                warnings=(f"callboard back failed: {error}",),
            )
        refresh_warnings.append(f"post-back refresh failed: {error}")
    suffix = (
        " It was marked away, so this hook ran `callboard back`;"
        " read `callboard inbox` for what was held."
        if away_ended
        else ""
    )
    return AutojoinResult(
        outcome="already_joined",
        handle=current.handle,
        route=current.route,
        existing=True,
        away_ended=away_ended,
        group=None,
        reason=None,
        note=f"This session is on callboard as `{current.handle}`.{suffix}",
        warnings=tuple(refresh_warnings),
    )


def _group_outcome(
    project: str, status: GroupOutcome, detail: str | None = None
) -> tuple[AutojoinGroup, str, tuple[str, ...]]:
    conversation = f"group:{project}"
    group = AutojoinGroup(project, conversation, status)
    if status == "joined":
        return group, f"joined its project group `{conversation}`", ()
    if status == "created":
        return group, f"created its project group `{conversation}`", ()
    if status == "closed":
        return group, f"`{conversation}` is closed, so it has no project group", ()
    reason = detail or "unknown error"
    return (
        group,
        f"could not join or create `{conversation}` ({reason})",
        (f"project group {conversation}: {reason}",),
    )


def _create_or_retry_group(
    conn: sqlite3.Connection,
    ctx: _Context,
    project: str,
    member: Participant,
    request: MembershipRequest,
) -> tuple[AutojoinGroup, str, tuple[str, ...]]:
    if ctx.remaining() <= 0:
        return _group_outcome(project, "failed", "timed out")
    _set_busy_timeout(conn, ctx.busy_timeout())
    try:
        start_group(
            conn,
            NewGroup(project, project, joinable=True),
            member,
            [],
            ctx.now_stamp,
            ctx.config.federation,
        )
        return _group_outcome(project, "created")
    except CallboardError as create_error:
        if create_error.code != "group_exists" or ctx.remaining() <= 0:
            return _group_outcome(project, "failed", str(create_error))
    _set_busy_timeout(conn, ctx.busy_timeout())
    try:
        change_group(conn, request, ctx.config.federation)
        return _group_outcome(project, "joined")
    except CallboardError as retry_error:
        if retry_error.code == "group_closed":
            return _group_outcome(project, "closed")
        return _group_outcome(project, "failed", str(retry_error))


def _join_project_group(
    ctx: _Context, project: str, member: Participant
) -> tuple[AutojoinGroup, str, tuple[str, ...]]:
    if ctx.remaining() <= 0:
        return _group_outcome(project, "failed", "timed out")
    try:
        with closing(open_store(ctx.path, busy_timeout=ctx.busy_timeout())) as conn:
            request = MembershipRequest(project, member, "join", member.handle, ctx.now_stamp)
            try:
                change_group(conn, request, ctx.config.federation)
                return _group_outcome(project, "joined")
            except CallboardError as error:
                if error.code == "group_closed":
                    return _group_outcome(project, "closed")
                if error.code != "conversation_not_found":
                    return _group_outcome(project, "failed", str(error))
            return _create_or_retry_group(conn, ctx, project, member, request)
    except (CallboardError, sqlite3.Error) as error:
        return _group_outcome(project, "failed", str(error))


def _skip_result(reason: str, note: str) -> AutojoinResult:
    return AutojoinResult(
        outcome="skipped",
        handle=None,
        route=None,
        existing=False,
        away_ended=False,
        group=None,
        reason=reason,
        note=note,
    )


def _failure_result(outcome: AutojoinOutcome, reason: str, note: str) -> AutojoinResult:
    return AutojoinResult(
        outcome=outcome,
        handle=None,
        route=None,
        existing=False,
        away_ended=False,
        group=None,
        reason=reason,
        note=note,
    )


def _resolve_target(
    ctx: _Context,
    session: BellhopSession,
    cwd: Path,
    options: AutojoinOptions,
    deps: AutojoinDeps,
) -> _JoinTarget | AutojoinResult:
    should_join_group = (
        options.join_group if options.join_group is not None else ctx.config.autojoin.project_group
    )
    if session.agent is not None and not should_join_group:
        base = sanitize(session.agent)
        if not base:
            return _skip_result(
                "invalid_handle",
                "Could not derive a valid handle from this directory, so the session did not join callboard.",
            )
        return _JoinTarget(base, None)
    lookup = (
        deps.checkout_of(cwd, ctx.deadline, ctx.now)
        if deps.checkout_of is not None
        else checkout_of(cwd, ctx.deadline, ctx.now, ctx.env)
    )
    if lookup.timed_out and (session.agent is None or ctx.remaining() <= 0):
        return _failure_result(
            "failed",
            "timeout",
            "Git checkout detection timed out, so this session did not join callboard.",
        )
    if lookup.checkout is not None and not lookup.timed_out:
        project = repo_name(lookup.origin, lookup.checkout)
        excluded = group_excluded(lookup.checkout, ctx.config.autojoin, ctx.env)
        group_project = project if (should_join_group and not excluded and project) else None
        base = (
            sanitize(session.agent)
            if session.agent is not None
            else default_handle(project, lookup.checkout)
        )
    elif session.agent is not None:
        group_project = None
        base = sanitize(session.agent)
    else:
        return _skip_result(
            "not_a_git_checkout",
            "This folder is not a git checkout, so the session did not join callboard.",
        )
    if not base:
        return _skip_result(
            "invalid_handle",
            "Could not derive a valid handle from this directory, so the session did not join callboard.",
        )
    return _JoinTarget(base, group_project)


def _preserves_away(config: Config, handle: str) -> bool:
    return any(rule.recipient == handle for rule in config.away.allow_group_rings)


def _join_new_session(
    ctx: _Context,
    session: BellhopSession,
    claimant_harness: str | None,
    target: _JoinTarget,
    taken: Mapping[str, str],
    options: AutojoinOptions,
) -> AutojoinResult:
    base = target.base
    held = (
        f"`{base}` is this agent's own handle, but someone else holds it, so this session did not"
        " join callboard. Do not join under another handle; report the conflict."
    )
    if session.agent is not None:
        if taken.get(base) == "human":
            return _failure_result("conflict", "handle_taken", held)
        candidates: Iterator[str] = iter((base,))
    else:
        try_base = taken.get(base) != "human" and base not in BROADCASTS
        candidates = chain((base,) if try_base else (), suffixed_handles(base, taken))
    last_reason = "timeout"
    last_note = "Callboard join timed out before trying a handle."
    for handle in candidates:
        if ctx.remaining() <= 0:
            break
        request = AgentJoin(
            session,
            claimant_harness,
            ctx.bellhop(),
            ctx.config,
            ctx.now_stamp,
            busy_timeout=ctx.busy_timeout(),
            preserve_away=_preserves_away(ctx.config, handle) and options.end_away is not True,
        )
        try:
            outcome = join_agent(ctx.path, handle, request)
        except (CallboardError, sqlite3.Error) as error:
            code = error.code if isinstance(error, CallboardError) else "store_unavailable"
            detail = str(error)
            last_reason = code
            last_note = f"`callboard join {handle}` failed: {detail}"
            if code != "handle_taken":
                return _failure_result("failed", code, last_note)
            if session.agent is not None:
                return _failure_result(
                    "conflict", "handle_taken", f"{held} Callboard said: {detail}"
                )
            conflict_handle = (
                error.extra.get("handle") if isinstance(error, CallboardError) else None
            )
            if conflict_handle not in (None, handle):
                return _failure_result(
                    "conflict",
                    "handle_taken",
                    f"This session's route conflicts with `{conflict_handle}`, so it did not join"
                    f" callboard. Callboard said: {detail}",
                )
            continue
        member = outcome.current
        if target.group_project is not None:
            group_result, group_text, group_warnings = _join_project_group(
                ctx, target.group_project, member
            )
        else:
            group_result, group_text, group_warnings = None, "has no project group here", ()
        away_note = AWAY_PRESERVED_NOTE if outcome.still_away else ""
        return AutojoinResult(
            outcome="joined",
            handle=member.handle,
            route=member.route,
            existing=False,
            away_ended=outcome.ended_away,
            group=group_result,
            reason=None,
            note=f"This session joined callboard as `{member.handle}` and {group_text}.{away_note}",
            warnings=group_warnings,
        )
    return _failure_result("failed", last_reason, last_note)


def _handle_existing(
    ctx: _Context, current: Participant, absent: Mapping[str, Away], options: AutojoinOptions
) -> AutojoinResult:
    should_end_away = (
        options.end_away
        if options.end_away is not None
        else (ctx.config.autojoin.end_away and not _preserves_away(ctx.config, current.handle))
    )
    if current.handle in absent and should_end_away:
        return _return_from_away(ctx, current)
    suffix = AWAY_PRESERVED_NOTE if current.handle in absent else ""
    return AutojoinResult(
        outcome="already_joined",
        handle=current.handle,
        route=current.route,
        existing=True,
        away_ended=False,
        group=None,
        reason=None,
        note=f"This session is on callboard as `{current.handle}`.{suffix}",
    )


def run_autojoin(
    runtime: Runtime,
    config: Config,
    options: AutojoinOptions = AutojoinOptions(),
    deps: AutojoinDeps = AutojoinDeps(),
) -> AutojoinResult:
    now = deps.now
    total_timeout = options.timeout if options.timeout is not None else config.autojoin.timeout
    deadline = now() + total_timeout
    if not config.autojoin.enabled:
        return _skip_result("disabled", "Startup autojoin is disabled by configuration.")
    hook_data = parse_hook_input(read_bounded_stdin(runtime, deadline, now))
    cwd = resolve_cwd(options.cwd, hook_data, env=runtime.env)
    skip_rule = match_skip_rule(config.autojoin, options.harness, cwd, runtime.env)
    if skip_rule is not None:
        return _skip_result("skip_rule", skip_rule.note or DEFAULT_SKIP_NOTE)
    bell_env = hook_env(options.harness, hook_data, runtime.env)
    wait_seconds = (
        options.wait_seconds if options.wait_seconds is not None else config.autojoin.wait_seconds
    )
    discovered = _discover_session(config, bell_env, wait_seconds, deadline, deps)
    if isinstance(discovered, CallboardError):
        if discovered.code == "not_in_session":
            return _failure_result(
                "not_in_session",
                "not_in_session",
                "bellhop does not know this session, so it did not join callboard."
                " Tell the user before you need another agent: it was started outside the launcher.",
            )
        return _failure_result(
            "failed",
            discovered.code,
            f"bellhop could not identify this session ({discovered}), so it did not join callboard.",
        )
    session, claimant_harness = discovered
    try:
        ctx = _Context(store_path(bell_env), config, bell_env, runtime.clock(), deadline, now)
        members, current, absent = _store_snapshot(ctx, session)
    except (CallboardError, sqlite3.Error) as error:
        code = error.code if isinstance(error, CallboardError) else "store_unavailable"
        return _failure_result(
            "failed",
            code,
            f"callboard store check failed ({error}), so this session did not join callboard.",
        )
    if current is not None:
        return _handle_existing(ctx, current, absent, options)
    target = _resolve_target(ctx, session, cwd, options, deps)
    if isinstance(target, AutojoinResult):
        return target
    taken = {
        member.handle: member.kind
        for member in members
        if member.kind == "human" or member.route is not None
    }
    return _join_new_session(ctx, session, claimant_harness, target, taken, options)
