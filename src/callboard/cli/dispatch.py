import argparse
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from importlib.metadata import PackageNotFoundError, version

from callboard.cli.admin import admin
from callboard.cli.autojoin import autojoin
from callboard.cli.chat import dm, group, mail
from callboard.cli.commands import archive, away, back, join, prune, restore, who
from callboard.cli.contacts import contacts
from callboard.cli.deletion import delete
from callboard.cli.doctor import doctor
from callboard.cli.federation import federation
from callboard.cli.invitations import invite
from callboard.cli.log import log
from callboard.cli.parsing import (
    PRIVATE_COMMANDS,
    attempts_untraced,
    contacts_inspection,
    json_requested,
    parse,
    private_operation,
    reclaim_inspection,
    worker_requested,
)
from callboard.cli.presentation import report_error
from callboard.cli.reading import (
    attachment,
    attention,
    conversations,
    history,
    inbox,
    read,
    receipts,
    search,
    thread,
)
from callboard.cli.security import security
from callboard.cli.sessions import sessions
from callboard.errors import CallboardError
from callboard.models import Runtime
from callboard.trace import working_directory

type Command = Callable[[argparse.Namespace, Runtime], int]

COMMANDS: Mapping[str, Command] = {
    "admin": admin,
    "archive": archive,
    "attachment": attachment,
    "attention": attention,
    "autojoin": autojoin,
    "away": away,
    "back": back,
    "conversations": conversations,
    "contacts": contacts,
    "delete": delete,
    "dm": dm,
    "doctor": doctor,
    "federation": federation,
    "group": group,
    "history": history,
    "inbox": inbox,
    "invite": invite,
    "join": join,
    "log": log,
    "mail": mail,
    "prune": prune,
    "read": read,
    "receipts": receipts,
    "restore": restore,
    "search": search,
    "security": security,
    "sessions": sessions,
    "thread": thread,
    "who": who,
}


DELETIONS = (("delete",), ("admin", "delete"))
UNTRACED = frozenset(
    {
        ("autojoin",),
        ("federation", "authorized-key"),
        ("federation", "receive"),
        ("federation", "service"),
        ("federation", "worker"),
        ("log",),
        ("contacts",),
        ("admin", "redact"),
        ("admin", "recovery-candidates"),
    }
)


def installed_version() -> str:
    try:
        return version("callboard")
    except PackageNotFoundError:
        return "0+unknown"


def _run(argv: Sequence[str], runtime: Runtime) -> tuple[tuple[str, ...], int | CallboardError]:
    command: tuple[str, ...] = ()
    try:
        args = parse(argv)
        name = args.command
        if name is not None:
            action = getattr(args, "action", None)
            command = (name,) if action is None else (name, action)
        if args.version:
            print(f"callboard {installed_version()}")
            return command, 0
        if name is None:
            raise CallboardError("missing command; see callboard --help", code="usage")
        return command, COMMANDS[name](args, runtime)
    except sqlite3.Error as error:
        return command, CallboardError(f"store error: {error}", code="store_unavailable")
    except CallboardError as error:
        if private_operation(argv) == ("admin", "redact") and error.code == "usage":
            extra = dict(error.extra)
            if "--apply" in argv:
                extra.setdefault("mode", "apply")
                extra.setdefault("applied", False)
                extra.setdefault("outcome", "not_applied")
                extra.setdefault("changed_this_run", False)
                extra.setdefault("verification", "not_started")
            message = (
                "apply requires maintenance acknowledgement"
                if str(error) == "apply requires maintenance acknowledgement"
                else "invalid redaction arguments"
            )
            return ("admin", "redact"), CallboardError(message, code="usage", extra=extra)
        if not command and error.code == "usage" and private_operation(argv) in DELETIONS:
            return private_operation(argv) or (), CallboardError(
                "invalid delete arguments; give one message id and pipe the reason on stdin or pass --no-reason",
                code="usage",
            )
        return command or private_operation(argv) or (), error


def command_fields(
    command: tuple[str, ...],
    argv: Sequence[str],
    env: Mapping[str, str],
    outcome: int | CallboardError,
    seconds: float,
) -> dict[str, object]:
    failure = outcome if isinstance(outcome, CallboardError) else None
    result = {
        "exit": failure.exit_code if failure else outcome,
        "code": failure.code if failure else None,
        "ms": round(seconds * 1000),
    }
    if command in PRIVATE_COMMANDS or (not command and failure is not None):
        return {"argv": list(command) or None, **result}
    return {
        "argv": list(argv),
        "cwd": working_directory(),
        "as": env.get("CALLBOARD_AS") or None,
        "error": str(failure) if failure else None,
        **result,
    }


def run(argv: Sequence[str], runtime: Runtime) -> int:
    started = time.monotonic()
    command, outcome = _run(argv, runtime)
    preview = command == ("prune",) and "--dry-run" in argv
    inspection = reclaim_inspection(argv)
    refused = not command and isinstance(outcome, CallboardError) and outcome.code == "usage"
    if (
        argv
        and command not in UNTRACED
        and not preview
        and not inspection
        and not contacts_inspection(argv)
        and not (refused and attempts_untraced(argv, UNTRACED))
    ):
        fields = command_fields(command, argv, runtime.env, outcome, time.monotonic() - started)
        runtime.trace("command", **fields)
    if isinstance(outcome, CallboardError):
        stamp = runtime.clock() if worker_requested(argv) else None
        report_error(outcome, json_mode=json_requested(argv), stamp=stamp)
        return outcome.exit_code
    return outcome
