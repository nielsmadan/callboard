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
from callboard.config import Config, Federation, load_config
from callboard.errors import CallboardError
from callboard.identity import route_inventory, validate_handle
from callboard.jsonout import error_payload, ok_payload
from callboard.models import Participant, Runtime
from callboard.paths import attachments_dir, config_path, data_dir, store_path
from callboard.ping import (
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


@dataclass(frozen=True)
class Check:
    name: str
    status: CheckStatus
    detail: str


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


def check_store(
    path: Path, *, upgrade: bool = False
) -> tuple[Check, list[Participant], list[dict[str, object]]]:
    try:
        path.stat()
    except ABSENT:
        return (
            Check("store", "warn", f"{path} absent; created by the first callboard command"),
            [],
            [],
        )
    except OSError as error:
        return Check("store", "fail", f"cannot access {path}: {error.strerror}"), [], []
    current = len(MIGRATIONS)
    try:
        with closing(connect_readonly(path)) as conn:
            version = schema_version(conn)
            with read_transaction(conn):
                members = participants(conn) if version == current else []
                failures = failed_receipts(conn) if version == current else []
        if upgrade and 0 < version < current:
            with closing(open_store(path)) as conn:
                version = schema_version(conn)
                with read_transaction(conn):
                    members = participants(conn)
                    failures = failed_receipts(conn)
    except CallboardError as error:
        return Check("store", "fail", str(error)), [], []
    except sqlite3.Error as error:
        return Check("store", "fail", f"cannot read {path}: {error}"), [], []
    if version > current:
        return (
            Check(
                "store",
                "fail",
                f"schema version {version} is newer than this callboard ({current})",
            ),
            [],
            [],
        )
    if version < current:
        return (
            Check("store", "warn", f"schema version {version}; migrates to {current} on next use"),
            [],
            [],
        )
    return (
        Check("store", "ok", f"schema version {version}, {len(members)} participants"),
        members,
        failures,
    )


def check_config(path: Path) -> tuple[Config, Check]:
    try:
        config = load_config(path)
    except CallboardError as error:
        return Config(), Check("config", "fail", f"{error}; using the defaults")
    detail = str(path) if path.exists() else f"{path} absent; using the defaults"
    return config, Check("config", "ok", detail)


def check_bellhop(bell: Caller) -> Check:
    try:
        found = executable(bell.command, bell.env)
    except CallboardError as error:
        return Check("bellhop", "fail", str(error))
    return Check("bellhop", "ok", found)


def _lines(checks: Sequence[Check], unresolved: Sequence[Participant]) -> list[str]:
    return [f"{check.status:<4}  {check.name:<8}  {check.detail}" for check in checks] + [
        f"unresolved: {member.handle} (route {member.route})" for member in unresolved
    ]


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


def _reping(
    runtime: Runtime, bell: Caller, federation: Federation | None
) -> tuple[int, int, list[str]]:
    path = config_path(runtime.env)
    with closing(open_store(store_path(runtime.env), check_same_thread=False)) as conn:
        now = runtime.clock()
        count, warnings = ring_messages(conn, None, bell, now, runtime.trace)
        warnings += confirm_deleted(conn, bell, runtime.clock())
        notices, notice_warnings = ring_notices(conn, bell, runtime.clock())
        warnings += notice_warnings
        if federation is not None:
            remote_count, remote_warnings = ring_remote_messages(
                conn,
                federation,
                bell,
                runtime.clock(),
                reload=lambda: load_config(path).federation,
                trace=runtime.trace,
            )
            return count + remote_count, notices, [*warnings, *remote_warnings]
        return count, notices, warnings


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
    store_check, members, failures = check_store(store_path(env), upgrade=args.reping)
    bellhop_check = check_bellhop(bell)
    routed = [member for member in members if member.kind == "agent" and member.route]
    listed, configured, complete, inventory_warnings = (
        route_inventory(bell) if routed else (set(), set(), True, [])
    )
    routes = [
        {
            "handle": member.handle,
            "route": member.route,
            "status": (
                "configured"
                if member.route in configured
                else "listed"
                if member.route in listed
                else "not_listed"
                if complete
                else "unknown"
            ),
        }
        for member in routed
    ]
    unresolved = [
        member
        for member, route in zip(routed, routes, strict=True)
        if route["status"] == "not_listed"
    ]
    if inventory_warnings:
        routes_check = Check(
            "routes", "warn", f"cannot check routes; {'; '.join(inventory_warnings)}"
        )
    elif unresolved:
        routes_check = Check(
            "routes",
            "warn",
            f"{len(unresolved)} of {len(routed)} routes not listed in this snapshot",
        )
    else:
        routes_check = Check(
            "routes",
            "ok",
            f"{len(routed)} routes listed or configured" if routed else "no agent routes to check",
        )
    checks = [
        check_data_dir(data_dir(env), os.getuid()),
        store_check,
        bellhop_check,
        routes_check,
        config_check,
    ]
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
    warnings: list[str] = []
    if args.reping:
        reping = _reping(runtime, bell, config.federation) if store_check.status == "ok" else None
        fields["repinged"] = None if reping is None else reping[0]
        fields["deletion_notices"] = None if reping is None else reping[1]
        warnings = [] if reping is None else reping[2]
        lines.append(
            "reping skipped; the store is not ok"
            if reping is None
            else f"re-rang {reping[0]} receipts"
        )
        if reping is not None and reping[1]:
            lines.append(f"sent {reping[1]} deletion notices")
        for warning in warnings:
            diagnostic(warning)
    if args.prune:
        pruned = _prune(runtime) if store_check.status == "ok" else None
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
