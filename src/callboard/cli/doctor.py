import argparse
import os
import sqlite3
import stat
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from callboard.attachments import Pruned, prune
from callboard.bellhop_client import Caller, caller_for, executable
from callboard.cli.presentation import diagnostic, emit
from callboard.config import Config, load_config
from callboard.errors import CallboardError
from callboard.identity import RouteInventory, route_inventory, validate_handle
from callboard.jsonout import error_payload, ok_payload
from callboard.models import Participant, Runtime
from callboard.paths import attachments_dir, config_path, data_dir, store_path
from callboard.ping import (
    AwayPolicy,
    confirm_deleted,
    ring_messages,
    ring_notices,
    ring_remote_messages,
)
from callboard.refs import is_uuid_session_id
from callboard.store import (
    MIGRATIONS,
    binding_guard,
    connect_readonly,
    exact_opencode_handles,
    failed_receipts,
    open_readonly,
    open_store,
    participants,
    read_transaction,
    reclaim_binding_is_active,
    route_binding,
    schema_version,
)

type CheckStatus = Literal["ok", "warn", "fail"]
type RouteStatus = Literal["configured", "listed", "not_listed", "unknown"]

EMPTY_ROUTE_INVENTORY = RouteInventory(
    listed=frozenset(),
    configured=frozenset(),
    exact_opencode_listed=frozenset(),
    exact_opencode_conflicting=frozenset(),
    complete=True,
    warnings=(),
)


@dataclass(frozen=True)
class Check:
    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True)
class StoreSnapshot:
    check: Check
    members: list[Participant]
    failures: list[dict[str, object]]
    exact_opencode: frozenset[str]


@dataclass(frozen=True)
class _RepingResult:
    repinged: int
    deletion_notices: int
    warnings: list[str]
    failures: list[dict[str, object]]


ABSENT = (FileNotFoundError, NotADirectoryError)


def check_data_dir(path: Path, uid: int) -> Check:
    try:
        info = path.stat()
    except ABSENT:
        return Check("data_dir", "warn", f"{path} absent; created by the first callboard command")
    except OSError as error:
        return Check("data_dir", "fail", f"cannot access {path}: {error.strerror}")
    if not stat.S_ISDIR(info.st_mode):
        return Check("data_dir", "fail", f"{path} is not a directory")
    owner = info.st_uid
    if owner != uid:
        return Check("data_dir", "fail", f"{path} is owned by uid {owner}, not {uid}")
    if not os.access(path, os.W_OK | os.X_OK):
        return Check("data_dir", "fail", f"{path} is not writable")
    return Check("data_dir", "ok", str(path))


def check_store(path: Path, *, upgrade: bool = False) -> StoreSnapshot:
    try:
        path.stat()
    except ABSENT:
        return StoreSnapshot(
            Check("store", "warn", f"{path} absent; created by the first callboard command"),
            [],
            [],
            frozenset(),
        )
    except OSError as error:
        return StoreSnapshot(
            Check("store", "fail", f"cannot access {path}: {error.strerror}"),
            [],
            [],
            frozenset(),
        )
    current = len(MIGRATIONS)
    try:
        with closing(connect_readonly(path)) as conn:
            version = schema_version(conn)
            with read_transaction(conn):
                members = participants(conn) if version == current else []
                failures = failed_receipts(conn) if version == current else []
                exact_opencode = (
                    exact_opencode_handles(conn, [member.handle for member in members])
                    if version == current
                    else frozenset()
                )
        if upgrade and 0 < version < current:
            with closing(open_store(path)) as conn:
                version = schema_version(conn)
                with read_transaction(conn):
                    members = participants(conn)
                    failures = failed_receipts(conn)
                    exact_opencode = exact_opencode_handles(
                        conn, [member.handle for member in members]
                    )
    except CallboardError as error:
        return StoreSnapshot(Check("store", "fail", str(error)), [], [], frozenset())
    except sqlite3.Error as error:
        return StoreSnapshot(
            Check("store", "fail", f"cannot read {path}: {error}"), [], [], frozenset()
        )
    if version > current:
        return StoreSnapshot(
            Check(
                "store",
                "fail",
                f"schema version {version} is newer than this callboard ({current})",
            ),
            [],
            [],
            frozenset(),
        )
    if version < current:
        return StoreSnapshot(
            Check("store", "warn", f"schema version {version}; migrates to {current} on next use"),
            [],
            [],
            frozenset(),
        )
    return StoreSnapshot(
        Check("store", "ok", f"schema version {version}, {len(members)} participants"),
        members,
        failures,
        exact_opencode,
    )


def check_config(path: Path) -> tuple[Config, Check]:
    try:
        config = load_config(path)
    except CallboardError as error:
        return Config(), Check("config", "fail", f"{error}; using the defaults")
    detail = str(path) if path.exists() else f"{path} absent; using the defaults"
    return config, Check("config", "ok", detail)


def _check_executable_path(found: str) -> str | None:
    try:
        info = Path(found).stat()
    except ABSENT:
        return f"{found} not found"
    except OSError as error:
        return f"cannot access {found}: {error.strerror}"
    except ValueError as error:
        return f"cannot access {found}: {error}"
    if stat.S_ISDIR(info.st_mode):
        return f"{found} is a directory"
    if not stat.S_ISREG(info.st_mode):
        return f"{found} is not a regular file"
    if not os.access(found, os.X_OK):
        return f"{found} is not executable"
    return None


def check_bellhop(bell: Caller) -> Check:
    try:
        found = executable(bell.command, bell.env)
    except CallboardError as error:
        return Check("bellhop", "fail", str(error))
    except ValueError as error:
        return Check("bellhop", "fail", f"cannot access {bell.command[0]}: {error}")
    issue = _check_executable_path(found)
    return Check("bellhop", "fail", issue) if issue is not None else Check("bellhop", "ok", found)


def _route_status(route: str, inventory: RouteInventory, *, exact_opencode: bool) -> RouteStatus:
    if exact_opencode:
        if route in inventory.exact_opencode_listed:
            return "listed"
        if route in inventory.exact_opencode_conflicting:
            return "unknown"
        return "not_listed" if inventory.complete else "unknown"
    if route in inventory.configured:
        return "configured"
    if route in inventory.listed:
        return "listed"
    return "not_listed" if inventory.complete else "unknown"


def _routes_check(
    routed: Sequence[Participant],
    unresolved: Sequence[Participant],
    unknown: Sequence[Participant],
    inventory_warnings: Sequence[str],
) -> Check:
    if inventory_warnings:
        return Check("routes", "warn", f"cannot check routes; {'; '.join(inventory_warnings)}")
    if unresolved and unknown:
        return Check(
            "routes",
            "warn",
            f"{len(unresolved)} of {len(routed)} routes not listed and"
            f" {len(unknown)} could not be verified in this snapshot",
        )
    if unresolved:
        return Check(
            "routes",
            "warn",
            f"{len(unresolved)} of {len(routed)} routes not listed in this snapshot",
        )
    if unknown:
        return Check(
            "routes",
            "warn",
            f"{len(unknown)} of {len(routed)} routes could not be verified in this snapshot",
        )
    return Check(
        "routes",
        "ok",
        f"{len(routed)} routes listed or configured" if routed else "no agent routes to check",
    )


def _reping_line(repinged: int | None, blocked: Sequence[str]) -> str:
    if repinged is not None:
        return f"re-rang {repinged} receipts"
    if len(blocked) == 1:
        return f"reping skipped; {blocked[0]} check is not ok"
    return f"reping skipped; {', '.join(blocked)} checks are not ok"


def _lines(checks: Sequence[Check], unresolved: Sequence[Participant]) -> list[str]:
    return [f"{check.status:<4}  {check.name:<8}  {check.detail}" for check in checks] + [
        f"unresolved: {member.handle} (route {member.route})" for member in unresolved
    ]


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


def _reping(runtime: Runtime, bell: Caller, config: Config) -> _RepingResult:
    path = config_path(runtime.env)
    away_rules = config.away.allow_group_rings
    away_policy = AwayPolicy(
        away_rules,
        (lambda: load_config(path).away.allow_group_rings) if away_rules else None,
    )
    with closing(open_store(store_path(runtime.env), check_same_thread=False)) as conn:
        now = runtime.clock()
        count, warnings = ring_messages(
            conn,
            None,
            bell,
            now,
            runtime.trace,
            away=away_policy,
        )
        warnings += confirm_deleted(conn, bell, runtime.clock())
        notices, notice_warnings = ring_notices(conn, bell, runtime.clock())
        warnings += notice_warnings
        if config.federation is not None:
            remote_count, remote_warnings = ring_remote_messages(
                conn,
                config.federation,
                bell,
                runtime.clock(),
                reload=lambda: load_config(path).federation,
                trace=runtime.trace,
            )
            count += remote_count
            warnings = [*warnings, *remote_warnings]
        with read_transaction(conn):
            failures = failed_receipts(conn)
        return _RepingResult(
            repinged=count,
            deletion_notices=notices,
            warnings=warnings,
            failures=failures,
        )


def _prune(runtime: Runtime) -> Pruned:
    with closing(open_store(store_path(runtime.env))) as conn:
        return prune(conn, attachments_dir(runtime.env), _epoch(runtime.clock()))


def _pruned_json(pruned: Pruned) -> dict[str, object]:
    return {
        "blobs": pruned.blobs,
        "blob_bytes": pruned.blob_bytes,
        "temp_files": pruned.temp_files,
        "wal_truncated": pruned.wal_truncated,
    }


def _pruned_line(pruned: Pruned | None) -> str:
    if pruned is None:
        return "prune skipped; the store is not ok"
    wal = (
        "truncated the WAL"
        if pruned.wal_truncated
        else "could not truncate the WAL while another connection reads it"
    )
    return (
        f"pruned {pruned.blobs} unreferenced attachment files ({pruned.blob_bytes} bytes)"
        f" and {pruned.temp_files} temp files; {wal}"
    )


def reclaim_diagnosis(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.reping or args.prune or args.as_handle is not None:
        raise CallboardError(
            "--reclaim-handle cannot be combined with --reping, --prune or --as", code="usage"
        )
    handle = validate_handle(args.reclaim_handle)
    config = load_config(config_path(runtime.env))
    designated = handle in config.auto_reclaim_handles
    path = store_path(runtime.env)
    provenance = "unknown"
    eligibility = "unknown"
    reason = "store unavailable"
    binding: tuple[str | None, str | None] = (None, None)
    revision: int | None = None
    try:
        conn = open_readonly(path)
        if conn is None:
            provenance, eligibility, reason = "no_binding", "ineligible", "no binding"
        else:
            with closing(conn), read_transaction(conn):
                binding = route_binding(conn, handle)
                active = reclaim_binding_is_active(conn, handle)
                revision, recorded = binding_guard(conn, handle)
            if binding[0] is None or binding[1] is None:
                provenance, eligibility, reason = "no_binding", "ineligible", "no binding"
            else:
                provenance = (
                    "enrolled"
                    if active
                    and binding[1] is not None
                    and revision is not None
                    and recorded == binding[1]
                    and is_uuid_session_id(recorded)
                    else "unverified"
                )
                if not designated:
                    eligibility, reason = "ineligible", "handle is not designated"
                elif provenance != "enrolled":
                    eligibility, reason = "ineligible", "current binding is not enrolled"
                elif binding[1] is not None and revision is not None:
                    eligibility, reason = (
                        "unknown",
                        "claimant identity cannot be established read-only",
                    )
    except (CallboardError, sqlite3.Error, ValueError) as error:
        reason = str(error)
    if not designated:
        eligibility, reason = "ineligible", "handle is not designated"
    result = {
        "handle": handle,
        "designated": designated,
        "provenance": provenance,
        "eligibility": eligibility,
        "reason": reason,
    }
    emit(
        ok_payload({"reclaim": result}),
        [
            f"{handle}: designated={str(designated).lower()} provenance={provenance} eligibility={eligibility} ({reason})"
        ],
        json_mode=args.json,
    )
    return 0


def doctor(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.reclaim_handle is not None:
        return reclaim_diagnosis(args, runtime)
    env = runtime.env
    config, config_check = check_config(config_path(env))
    bell = caller_for(config.ping_command, env, runtime.deadline)
    bellhop_check = check_bellhop(bell)
    can_upgrade = args.reping and config_check.status == "ok" and bellhop_check.status == "ok"
    store = check_store(store_path(env), upgrade=can_upgrade)
    routed = [
        (member, member.route)
        for member in store.members
        if member.kind == "agent" and member.route
    ]
    inventory = (
        EMPTY_ROUTE_INVENTORY
        if not routed
        else RouteInventory(
            listed=frozenset(),
            configured=frozenset(),
            exact_opencode_listed=frozenset(),
            exact_opencode_conflicting=frozenset(),
            complete=False,
            warnings=(bellhop_check.detail,),
        )
        if bellhop_check.status != "ok"
        else route_inventory(bell)
    )
    routes = [
        {
            "handle": member.handle,
            "route": route,
            "status": _route_status(
                route, inventory, exact_opencode=member.handle in store.exact_opencode
            ),
        }
        for member, route in routed
    ]
    unresolved = [
        member
        for (member, _), route in zip(routed, routes, strict=True)
        if route["status"] == "not_listed"
    ]
    unknown = [
        member
        for (member, _), route in zip(routed, routes, strict=True)
        if route["status"] == "unknown"
    ]
    routes_check = _routes_check(
        [member for member, _ in routed], unresolved, unknown, inventory.warnings
    )
    checks = [
        check_data_dir(data_dir(env), os.getuid()),
        store.check,
        bellhop_check,
        routes_check,
        config_check,
    ]
    failures = store.failures
    warnings: list[str] = []
    reping: _RepingResult | None = None
    reping_blocked: list[str] = []
    if args.reping:
        reping_blocked = [
            check.name
            for check in (store.check, bellhop_check, config_check)
            if check.status != "ok"
        ]
        if not reping_blocked:
            reping = _reping(runtime, bell, config)
            warnings = reping.warnings
            failures = reping.failures
    fields: dict[str, object] = {
        "checks": [
            {"name": check.name, "status": check.status, "detail": check.detail} for check in checks
        ],
        "unresolved": [{"handle": member.handle, "route": member.route} for member in unresolved],
        "routes": routes,
        "failed_receipts": failures,
    }
    lines = _lines(checks, unresolved)
    lines.extend(f"route: {row['handle']} ({row['route']}): {row['status']}" for row in routes)
    lines.extend(f"failed receipt: {row['message_id']} to {row['recipient']}" for row in failures)
    if args.reping:
        fields["repinged"] = None if reping is None else reping.repinged
        fields["deletion_notices"] = None if reping is None else reping.deletion_notices
        lines.append(_reping_line(None if reping is None else reping.repinged, reping_blocked))
        if reping is not None and reping.deletion_notices:
            lines.append(f"sent {reping.deletion_notices} deletion notices")
        for warning in warnings:
            diagnostic(warning)
    if args.prune:
        pruned = _prune(runtime) if store.check.status == "ok" else None
        fields["pruned"] = None if pruned is None else _pruned_json(pruned)
        lines.append(_pruned_line(pruned))
    failed = [check.name for check in checks if check.status == "fail"]
    if not failed:
        emit(ok_payload(fields, warnings), lines, json_mode=args.json)
        return 0
    error = CallboardError(
        f"{len(failed)} check{'s' if len(failed) > 1 else ''} failed: {', '.join(failed)}",
        code="doctor_failed",
    )
    emit({**error_payload(error), "warnings": warnings, **fields}, lines, json_mode=args.json)
    if not args.json:
        diagnostic(str(error))
    return error.exit_code
