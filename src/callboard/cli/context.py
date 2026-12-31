import argparse
import fcntl
import os
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from typing import Literal

from callboard.attachments import checked_paths, copy_attachments
from callboard.bellhop_client import Caller, caller_for
from callboard.config import Config, load_config
from callboard.errors import CallboardError
from callboard.identity import resolve_caller
from callboard.models import (
    Attachment,
    AuditOutcome,
    Emit,
    Message,
    Participant,
    Runtime,
    WaitingRing,
)
from callboard.paths import attachments_dir, config_path, store_path
from callboard.ping import NO_AWAY_POLICY, AwayPolicy, ring_messages, ring_notices, settle
from callboard.security import ScreenAction, ScreenResult, screen
from callboard.store import insert_audit, open_store, record_agent_activity, write


@dataclass(frozen=True)
class Destination:
    recipients: Sequence[str]
    subject: str | None = None


@dataclass(frozen=True)
class Admitted:
    screening: ScreenResult
    files: Sequence[Attachment]

    @property
    def flag(self) -> AuditOutcome | None:
        result = self.screening
        if result.action == "flag":
            return AuditOutcome("flag", result.model, result.score, result.category)
        return None


def active_caller(
    conn: sqlite3.Connection, as_handle: str | None, bell: Caller, now: str
) -> Participant:
    caller = resolve_caller(conn, as_handle, bell)
    if caller.kind == "agent" and not record_agent_activity(conn, caller.handle, now):
        return resolve_caller(conn, as_handle, bell)
    return caller


@contextmanager
def as_caller(
    args: argparse.Namespace, runtime: Runtime, bell: Caller
) -> Iterator[tuple[sqlite3.Connection, Participant]]:
    with closing(open_store(store_path(runtime.env))) as conn:
        yield conn, active_caller(conn, args.as_handle, bell, runtime.clock())


def body_of(text: str | None, runtime: Runtime, *, attached: bool = False) -> str:
    try:
        raw = runtime.stdin() if text is None or text == "-" else text
    except UnicodeDecodeError as error:
        raise CallboardError("stdin is not valid UTF-8 text", code="usage") from error
    body = raw.rstrip("\n")
    if not body.strip() and not attached:
        raise CallboardError("empty message; pass TEXT or pipe it on stdin", code="usage")
    if body.strip() == "-":
        raise CallboardError("the message is only '-'; pass TEXT or pipe it on stdin", code="usage")
    return body


def settings(runtime: Runtime) -> Config:
    return load_config(config_path(runtime.env))


def attach(sources: list[str], runtime: Runtime, config: Config) -> list[Attachment]:
    if not sources:
        return []
    return copy_attachments(
        sources, attachments_dir(runtime.env), config.max_attachment_bytes, runtime.token
    )


@dataclass(frozen=True)
class Screening:
    noun: str
    refused: frozenset[ScreenAction]
    filenames: tuple[str, ...] = ()


def _screened(
    conn: sqlite3.Connection,
    draft: Message,
    destination: Destination,
    config: Config,
    runtime: Runtime,
    policy: Screening,
) -> ScreenResult:
    try:
        result = screen(config, destination.subject, draft.body, policy.filenames, runtime.env)
    except CallboardError as error:
        with write(conn):
            insert_audit(
                conn, draft, destination.recipients, AuditOutcome("error", error_code=error.code)
            )
        raise CallboardError(
            str(error), code=error.code, extra={**error.extra, "attempt_id": draft.id}
        ) from error
    if result.action in policy.refused:
        with write(conn):
            insert_audit(
                conn,
                draft,
                destination.recipients,
                AuditOutcome("reject", result.model, result.score, result.category),
            )
        raise CallboardError(
            f"{draft.id}: {policy.noun} rejected by screening",
            code="screening_rejected",
            extra={"attempt_id": draft.id},
        )
    return result


def admit(
    conn: sqlite3.Connection,
    draft: Message,
    destination: Destination,
    sources: list[str],
    config: Config,
    runtime: Runtime,
) -> Admitted:
    filenames = (
        tuple(path.name for path in checked_paths(sources, config.max_attachment_bytes))
        if config.security.enabled
        else ()
    )
    policy = Screening("message", frozenset({"reject"}), filenames)
    result = _screened(conn, draft, destination, config, runtime, policy)
    return Admitted(result, attach(sources, runtime, config))


@contextmanager
def group_attachment_guard(runtime: Runtime) -> Iterator[None]:
    try:
        directory = os.open(store_path(runtime.env).parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise CallboardError(
            f"cannot open the store directory: {error}", code="store_unavailable"
        ) from error
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
        except OSError as error:
            raise CallboardError(
                f"cannot lock the store directory: {error}", code="store_unavailable"
            ) from error
        yield
    finally:
        os.close(directory)


def draft_of(
    conversation_id: str,
    sender: str,
    body: str,
    parent_id: str | None,
    runtime: Runtime,
    route: str | None = None,
) -> Message:
    return Message(
        f"cb_{runtime.token()}",
        conversation_id,
        sender,
        body,
        parent_id,
        runtime.clock(),
        sender_route=route,
    )


def session_route(args: argparse.Namespace, runtime: Runtime, caller: Participant) -> str | None:
    named = args.as_handle is not None or runtime.env.get("CALLBOARD_AS")
    return None if named else caller.route


def screen_text(
    conn: sqlite3.Connection,
    draft: Message,
    recipients: Sequence[str],
    config: Config,
    runtime: Runtime,
    noun: Literal["description", "away note", "deletion reason"],
) -> None:
    if config.security.enabled:
        policy = Screening(noun, frozenset({"flag", "reject"}))
        _screened(conn, draft, Destination(recipients), config, runtime, policy)


def bellhop(runtime: Runtime, config: Config) -> Caller:
    return caller_for(config.ping_command, runtime.env, runtime.deadline)


def ring(
    conn: sqlite3.Connection,
    message_id: str,
    bell: Caller,
    now: str,
    trace: Emit,
    *,
    away: AwayPolicy = NO_AWAY_POLICY,
) -> list[str]:
    _, warnings = ring_messages(conn, [message_id], bell, now, trace, away=away)
    ring_notices(conn, bell, now, message_id)
    return warnings


def settle_read(
    conn: sqlite3.Connection,
    waiting: Sequence[WaitingRing],
    bell: Caller,
    runtime: Runtime,
    *,
    clear_holder: bool = False,
) -> None:
    if not waiting:
        return
    sys.stdout.flush()
    with suppress(KeyboardInterrupt):
        settle(conn, waiting, bell, runtime.clock(), runtime.trace, clear_holder=clear_holder)
