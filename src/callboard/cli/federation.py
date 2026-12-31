import argparse
import os
import signal
import sqlite3
import sys
import syslog
import time
from collections.abc import Callable, Mapping
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol, assert_never

from callboard.bellhop_client import Caller, caller_for
from callboard.cli.context import bellhop, settings
from callboard.cli.federation_setup import authorize_key, render_service
from callboard.cli.parsing import AS_REFUSED
from callboard.cli.presentation import diagnostic, emit
from callboard.config import Config, Federation, Peer, load_receiver_config
from callboard.errors import CallboardError
from callboard.federation import (
    MAX_WORK_PER_PEER,
    DrainBudget,
    DrainResult,
    ReceiveOptions,
    direct_destination,
    drain_peer,
    receive_direct,
    receive_read_ack,
)
from callboard.federation_store import (
    EditRejection,
    check_screening_refusal,
    find_origin,
    reserve_intake,
    screening_attempt_id,
)
from callboard.federation_wire import (
    DELIVER_DM,
    READ_ACK,
    Direct,
    Origin,
    ReadAck,
    accepted,
    decode_direct,
    decode_read_ack,
    fingerprint,
)
from callboard.group_store import prior_change
from callboard.group_wire import (
    GROUP_OPERATIONS,
    GroupEdit,
    GroupEvent,
    GroupExchange,
    GroupMetadata,
    GroupSubmission,
    decode_group,
    group_accepted,
)
from callboard.groups import (
    GroupReceiver,
    edit_screening_destination,
    group_lookup,
    group_screening_destination,
    metadata_screening_destination,
    receive_group,
)
from callboard.jsonout import ok_payload
from callboard.models import AuditOutcome, Message, RosterEntry, Runtime
from callboard.paths import (
    checked_directory,
    checked_executable,
    open_checked_file,
    require_absolute,
    store_path,
)
from callboard.ping import ring_notices, ring_remote_messages
from callboard.refs import NAME
from callboard.security import screen
from callboard.store import (
    FEDERATION_BUSY_SECONDS,
    PeerRefresh,
    PeerRosterCapacityError,
    PeerSnapshot,
    begin_peer_refresh,
    check_machine,
    durable_write,
    export_local_roster,
    insert_audit,
    local_roster_revision,
    open_receiver_store,
    open_store,
    outbox_lock,
    pin_machine,
    read_transaction,
    replace_peer_snapshot,
    screening_refusal,
    worker_lock,
)
from callboard.transport import (
    DIRECTORY,
    DIRECTORY_PAGE,
    EXCHANGE_SECONDS,
    MAX_ROSTER_ENTRIES,
    SSH_COMMAND,
    DirectoryCursor,
    ExchangeError,
    Refusal,
    Request,
    decode_directory,
    decode_directory_cursor,
    decode_directory_page,
    decode_request,
    directory_page_payload,
    directory_payload,
    encode_refusal,
    encode_response,
    exchange,
    read_frame,
    seconds_left,
    write_frame,
)
from callboard.trusted_paths import FEDERATION_PATH, resolved_search_path

POLL_SECONDS = 2.0
ROSTER_SECONDS = 30.0
DIRECTORY_REFRESH_SECONDS = 30.0
MAX_CACHED_ROSTER_ENTRIES = 16_384
MAX_BACKOFF_SECONDS = 60.0
OUTAGE_REMINDER_SECONDS = 900.0
OUTBOX_SECONDS = 18.0
WORKER_BATCH = 4
MIN_INTAKE_DISK_BYTES = 512 * 1024 * 1024


class DirectorySend(Protocol):
    def __call__(
        self,
        peer: Peer,
        machine: str,
        operation: str,
        payload: Mapping[str, object],
        /,
        *,
        timeout: float = EXCHANGE_SECONDS,
    ) -> dict[str, object]: ...


def _directory_roster(
    fetch: Callable[[str, Mapping[str, object]], dict[str, object]],
) -> tuple[RosterEntry, ...]:
    try:
        return decode_directory(fetch(DIRECTORY, {}))
    except ExchangeError as error:
        if (error.kind, error.code) != ("temporary", "roster_limit"):
            raise
    roster: list[RosterEntry] = []
    cursor = None
    while True:
        page = decode_directory_page(
            fetch(DIRECTORY_PAGE, {} if cursor is None else cursor.payload()), cursor
        )
        cursor = page.next_cursor
        size = len(roster) + len(page.roster)
        if size > MAX_CACHED_ROSTER_ENTRIES or (
            size == MAX_CACHED_ROSTER_ENTRIES and cursor is not None
        ):
            raise ExchangeError(
                "temporary", "peer directory exceeds the cache entry limit", code="roster_limit"
            )
        roster.extend(page.roster)
        if cursor is None:
            return tuple(roster)


def refresh_peer(
    conn: sqlite3.Connection,
    machine: str,
    peer: Peer,
    clock: Callable[[], str],
    *,
    store: Path,
    send: DirectorySend,
) -> PeerSnapshot:
    now = time.monotonic
    deadline = now() + DIRECTORY_REFRESH_SECONDS

    def fetch(operation: str, payload: Mapping[str, object]) -> dict[str, object]:
        remaining = deadline - now()
        try:
            timeout = min(EXCHANGE_SECONDS, seconds_left(deadline, now))
            response = send(peer, machine, operation, payload, timeout=timeout)
            seconds_left(deadline, now)
        except ExchangeError as error:
            if (
                operation == DIRECTORY_PAGE
                and error.kind == "timeout"
                and (remaining <= EXCHANGE_SECONDS or now() >= deadline)
            ):
                raise ExchangeError(
                    "timeout", "peer directory refresh timed out", code="roster_timeout"
                ) from error
            raise
        return response

    check_machine(conn, machine)
    refresh = begin_peer_refresh(conn, peer.name)
    roster = _directory_roster(fetch)
    try:
        return replace_peer_snapshot(
            conn,
            peer.name,
            roster,
            clock(),
            machine=machine,
            refresh=PeerRefresh(refresh, _intake_space(store)),
        )
    except PeerRosterCapacityError as error:
        raise ExchangeError("temporary", str(error), code="roster_capacity") from error


def _error_details(error: ExchangeError) -> dict[str, str]:
    return {"kind": error.kind, "code": error.code, "message": str(error)}


def _outbox_fields(drained: DrainResult) -> dict[str, object]:
    fields: dict[str, object] = {
        "completed": drained.completed,
        "failed": drained.failed,
        "queued": drained.remaining,
    }
    outbox_error = drained.error or drained.deferred_error
    if outbox_error is not None:
        fields["error"] = _error_details(outbox_error)
    if drained.membership_rejections:
        fields["membership_rejections"] = [asdict(item) for item in drained.membership_rejections]
    if drained.edit_rejections:
        fields["edit_rejections"] = [asdict(item) for item in drained.edit_rejections]
    if drained.metadata_rejections:
        fields["metadata_rejections"] = [asdict(item) for item in drained.metadata_rejections]
    return fields


def _format_edit_rejection(peer: str, item: EditRejection) -> str:
    if item.action == "rename":
        return f"{peer} outbox: rename {item.group} to group:{item.name} ({item.id}): {item.error}"
    if item.action == "describe":
        return f"{peer} outbox: describe {item.group} ({item.id}): {item.error}"
    assert_never(item.action)


def _rejection_lines(peer: str, drained: DrainResult) -> list[str]:
    return [
        *(
            f"{peer} outbox: {item.action} {item.target} in {item.group} ({item.id}): {item.error}"
            for item in drained.membership_rejections
        ),
        *(_format_edit_rejection(peer, item) for item in drained.edit_rejections),
        *(
            f"{peer} outbox: metadata {item.group} (name {item.name}): {item.error}"
            for item in drained.metadata_rejections
        ),
    ]


def _authorized_sender(
    load: Callable[[], Federation | None],
    *,
    now: Callable[[], float],
    check_credentials: bool = False,
) -> DirectorySend:
    def send(
        target: Peer,
        sender: str,
        operation: str,
        payload: Mapping[str, object],
        *,
        timeout: float = EXCHANGE_SECONDS,
    ) -> dict[str, object]:
        try:
            current = load()
        except CallboardError as error:
            raise ExchangeError("protocol", f"cannot reload peer configuration: {error}") from error
        if current is None or current.machine != sender or target not in current.peers:
            raise ExchangeError("protocol", "peer configuration changed")
        if check_credentials:
            try:
                _check_credentials(target)
            except (OSError, ValueError) as error:
                raise ExchangeError("ssh", str(error)) from error
        return exchange(target, sender, operation, payload, timeout=timeout, now=now)

    return send


@dataclass(frozen=True)
class SyncResult:
    fields: dict[str, object]
    lines: list[str]
    diagnostics: list[str]
    failed: bool


def _sync_peer(
    conn: sqlite3.Connection,
    machine: str,
    peer: Peer,
    clock: Callable[[], str],
    *,
    store: Path,
    send: DirectorySend,
) -> SyncResult:
    lines: list[str] = []
    diagnostics: list[str] = []
    failed = False
    limit = MAX_WORK_PER_PEER
    result: dict[str, object] = {"peer": peer.name}
    try:
        snapshot = refresh_peer(conn, machine, peer, clock, store=store, send=send)
    except ExchangeError as error:
        result.update(status="failed", error=_error_details(error))
        failed = True
        if error.kind not in ("rejected", "temporary") and (error.kind, error.code) != (
            "timeout",
            "roster_timeout",
        ):
            limit = 0
        diagnostics.append(f"{peer.name}: {error}")
    else:
        result.update(
            status="refreshed",
            last_refresh=snapshot.last_refresh,
            participants=len(snapshot.roster),
        )
        lines.append(f"refreshed {peer.name} ({len(snapshot.roster)} participants)")

    with outbox_lock(store, peer.name) if limit else nullcontext(False) as acquired:
        drained = drain_peer(
            conn, machine, peer, send, budget=DrainBudget(limit if acquired else 0)
        )
    outbox_error = drained.error or drained.deferred_error
    if drained.completed or drained.failed or drained.remaining or outbox_error is not None:
        result["outbox"] = _outbox_fields(drained)
        lines.append(
            f"{peer.name} outbox: {drained.completed} completed, {drained.failed} failed,"
            f" {drained.remaining} queued"
        )
    diagnostics.extend(_rejection_lines(peer.name, drained))
    if drained.deferred_error is not None and (
        drained.error is None or drained.error.code != drained.deferred_error.code
    ):
        diagnostics.append(f"{peer.name} outbox: {drained.deferred_error}")
    if drained.error is not None:
        diagnostics.append(f"{peer.name} outbox: {drained.error}")
    return SyncResult(
        result, lines, diagnostics, failed or drained.failed > 0 or outbox_error is not None
    )


def _sync(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.peer is not None and NAME.fullmatch(args.peer) is None:
        raise CallboardError("invalid federation peer name", code="usage")
    config = settings(runtime)
    federation = config.federation
    if federation is None:
        raise CallboardError("configure federation before syncing", code="invalid_config")
    peers = tuple(peer for peer in federation.peers if args.peer is None or peer.name == args.peer)
    if args.peer is not None and not peers:
        raise CallboardError("unknown federation peer", code="unknown_handle")
    results: list[dict[str, object]] = []
    lines: list[str] = []
    failed = False
    store = store_path(runtime.env)

    def reload() -> Federation | None:
        return settings(runtime).federation

    send = _authorized_sender(reload, now=time.monotonic)
    with closing(open_store(store, check_same_thread=False)) as conn:
        check_machine(conn, federation.machine)
        bell = bellhop(runtime, config)
        notified, warnings = ring_remote_messages(
            conn,
            Federation(federation.machine, peers),
            bell,
            runtime.clock(),
            reload=reload,
            trace=runtime.trace,
        )
        warnings += ring_notices(conn, bell, runtime.clock(), unsent=True)[1]
        for peer in peers:
            result = _sync_peer(
                conn,
                federation.machine,
                peer,
                runtime.clock,
                store=store,
                send=send,
            )
            results.append(result.fields)
            lines.extend(result.lines)
            failed = failed or result.failed
            if not args.json:
                for message in result.diagnostics:
                    diagnostic(message)
    fields: dict[str, object] = {"peers": results}
    if notified or warnings:
        fields["notifications"] = notified
    if notified:
        lines.append(f"processed {notified} remote notifications")
    if not args.json:
        for warning in warnings:
            diagnostic(warning)
    if failed:
        if not args.json:
            emit({}, lines, json_mode=False)
        raise CallboardError(
            "could not complete federation sync",
            code="federation_failed",
            extra={**fields, "warnings": warnings},
        )
    emit(
        ok_payload(fields, warnings),
        lines or ["no federation peers configured"],
        json_mode=args.json,
    )
    return 0


@dataclass(frozen=True)
class DirectoryOutage:
    error: str
    since: str
    remind_at: float


def _directory_failed(
    outage: DirectoryOutage | None, error: str, now: float, stamp: str
) -> tuple[DirectoryOutage, str | None]:
    remind_at = now + OUTAGE_REMINDER_SECONDS
    if outage is None:
        return DirectoryOutage(error, stamp, remind_at), error
    if error == outage.error and now < outage.remind_at:
        return outage, None
    return DirectoryOutage(error, outage.since, remind_at), f"{error}; failing since {outage.since}"


@dataclass(frozen=True)
class PeerSchedule:
    peer: Peer
    due: float = 0
    roster_due: float = 0
    backoff: float = 0
    roster_backoff: float = 0
    receipts_next: bool = False
    cooldown_until: tuple[tuple[str, float], ...] = ()
    outage: DirectoryOutage | None = None

    @property
    def next_due(self) -> float:
        return min(self.due, self.roster_due)


@dataclass(frozen=True)
class WorkerPaths:
    config: Path
    store: Path
    bellhop: Path


def _backoff(seconds: float) -> float:
    return min(MAX_BACKOFF_SECONDS, max(POLL_SECONDS * 2, seconds * 2))


def _check_credentials(peer: Peer) -> None:
    for path, private in ((peer.identity_file, True), (peer.known_hosts_file, False)):
        with checked_directory(path.parent) as directory:
            os.close(open_checked_file(directory, path.name, os.O_RDONLY, private=private))


def _worker_peer(
    conn: sqlite3.Connection,
    machine: str,
    scheduled: PeerSchedule,
    paths: WorkerPaths,
    clock: Callable[[], str],
    report: Callable[[str], None],
) -> PeerSchedule:
    now = time.monotonic
    peer = scheduled.peer
    send = _authorized_sender(
        lambda: _configured_federation(paths.config), now=now, check_credentials=True
    )
    if scheduled.roster_due <= scheduled.due:
        outage: DirectoryOutage | None = None
        try:
            refresh_peer(conn, machine, peer, clock, store=paths.store, send=send)
        except (CallboardError, sqlite3.Error, ExchangeError) as error:
            outage, line = _directory_failed(scheduled.outage, str(error), now(), clock())
            if line is not None:
                report(f"{peer.name} directory: {line}")
            roster_backoff = _backoff(scheduled.roster_backoff)
        else:
            if scheduled.outage is not None:
                report(
                    f"{peer.name} directory: recovered; had failed since {scheduled.outage.since}"
                )
            roster_backoff = 0.0
        return replace(
            scheduled,
            roster_due=now() + (roster_backoff or ROSTER_SECONDS),
            roster_backoff=roster_backoff,
            outage=outage,
        )

    receipts_next = scheduled.receipts_next
    backoff = 0.0
    again = False
    now_t = now()
    active_cooldown = {
        operation: until for operation, until in scheduled.cooldown_until if until > now_t
    }
    try:
        with outbox_lock(paths.store, peer.name, checked=True) as acquired:
            start_by = now() + (OUTBOX_SECONDS - EXCHANGE_SECONDS)
            budget = DrainBudget(
                WORKER_BATCH if acquired else 0,
                lambda: now() <= start_by,
                frozenset(active_cooldown),
            )
            drained = drain_peer(
                conn,
                machine,
                peer,
                send,
                budget=budget,
                receipts_next=receipts_next,
            )
        receipts_next = drained.receipts_next
        if drained.cooldown_operations:
            until = now() + MAX_BACKOFF_SECONDS
            for operation in drained.cooldown_operations:
                active_cooldown[operation] = until
        for line in _rejection_lines(peer.name, drained):
            report(line)
        if drained.deferred_error is not None and (
            drained.error is None or drained.error.code != drained.deferred_error.code
        ):
            report(f"{peer.name} outbox: {drained.deferred_error}")
        if drained.error is not None:
            raise drained.error
        if drained.failed:
            report(f"{peer.name}: {drained.failed} exchanges permanently rejected")
        if acquired and drained.actionable_remaining:
            again = bool(drained.completed or drained.failed)
            if not again:
                backoff = _backoff(scheduled.backoff)
    except (OSError, ValueError, CallboardError, sqlite3.Error, ExchangeError) as error:
        report(f"{peer.name} outbox: {error}")
        backoff = _backoff(scheduled.backoff)
    return replace(
        scheduled,
        due=now() + (0.0 if again else backoff or POLL_SECONDS),
        backoff=backoff,
        receipts_next=receipts_next,
        cooldown_until=tuple(sorted(active_cooldown.items())),
    )


def _configured_federation(path: Path) -> Federation:
    federation = load_receiver_config(path).federation
    if federation is None:
        raise CallboardError(
            "configure federation before starting the worker", code="invalid_config"
        )
    return federation


def _worker_caller(paths: WorkerPaths, runtime: Runtime, installers: frozenset[int]) -> Caller:
    program = checked_executable(paths.bellhop, trusted_install_uids=installers)
    env = runtime.env
    if (path := env.get(FEDERATION_PATH)) is not None:
        env = {**env, "PATH": resolved_search_path(path, installers)}
    return caller_for((str(program),), env, runtime.deadline)


def _worker_loop(
    paths: WorkerPaths,
    runtime: Runtime,
    report: Callable[[str], None],
) -> None:
    now = time.monotonic
    pending: dict[str, PeerSchedule] = {}
    config_error: str | None = None
    notify_at = notify_backoff = 0.0
    while True:
        try:
            federation = _configured_federation(paths.config)
        except CallboardError as error:
            if str(error) != config_error:
                report(str(error))
            config_error = str(error)
            time.sleep(POLL_SECONDS)
            continue
        if config_error is not None:
            report("configuration restored")
            config_error = None

        configured = {peer.name: peer for peer in federation.peers}
        pending = {
            peer.name: prior
            if (prior := pending.get(peer.name)) is not None and prior.peer == peer
            else PeerSchedule(peer)
            for name in dict.fromkeys((*pending, *configured))
            if (peer := configured.get(name)) is not None
        }
        scheduled = min(pending.values(), key=lambda item: item.next_due, default=None)
        start = now()
        next_due = notify_at if scheduled is None else min(notify_at, scheduled.next_due)
        if next_due > start:
            time.sleep(min(POLL_SECONDS, next_due - start))
            continue
        with closing(open_receiver_store(paths.store, check_same_thread=False)) as conn:
            check_machine(conn, federation.machine)
            if notify_at <= start:
                try:
                    caller = _worker_caller(paths, runtime, federation.trusted_install_uids)
                except (OSError, ValueError, CallboardError) as error:
                    notified, warnings = 0, [str(error)]
                else:
                    notified, warnings = ring_remote_messages(
                        conn,
                        federation,
                        caller,
                        runtime.clock(),
                        reload=lambda: _configured_federation(paths.config),
                        trace=runtime.trace,
                    )
                    notice_sent, notice_warnings = ring_notices(
                        conn, caller, runtime.clock(), unsent=True
                    )
                    notified += notice_sent
                    warnings.extend(notice_warnings)
                for warning in dict.fromkeys(warnings):
                    report(warning)
                notify_backoff = _backoff(notify_backoff) if warnings and not notified else 0
                notify_at = now() + (notify_backoff or POLL_SECONDS)
            elif scheduled is not None:
                name = scheduled.peer.name
                pending.pop(name)
                pending[name] = _worker_peer(
                    conn, federation.machine, scheduled, paths, runtime.clock, report
                )


def _stop_worker(_signum: int, _frame: object) -> None:
    raise SystemExit(0)


def _worker(args: argparse.Namespace, runtime: Runtime) -> int:
    def notice(message: str) -> None:
        if args.syslog:
            syslog.syslog(syslog.LOG_NOTICE, f"callboard federation worker: {message}")

    def report(message: str) -> None:
        notice(message)
        diagnostic(message, stamp=runtime.clock())

    old_sigterm = signal.signal(signal.SIGTERM, _stop_worker)
    try:
        config = require_absolute(args.config)
        store = require_absolute(args.store)
        federation = _configured_federation(config)
        checked_executable(args.bellhop, trusted_install_uids=federation.trusted_install_uids)
        with worker_lock(store) as acquired:
            if not acquired:
                raise CallboardError(
                    "a federation worker already holds this store", code="federation_failed"
                )
            with closing(open_receiver_store(store)) as conn:
                check_machine(conn, federation.machine)
            report("federation worker started")
            _worker_loop(WorkerPaths(config, store, args.bellhop), runtime, report)
    except (OSError, ValueError) as error:
        message = f"cannot start federation worker: {error}"
        notice(message)
        raise CallboardError(message, code="federation_failed") from error
    except (CallboardError, sqlite3.Error) as error:
        notice(str(error))
        raise
    finally:
        signal.signal(signal.SIGTERM, old_sigterm)
    return 0


def _authorize(config_path: Path, peer_name: str, original: str | None) -> Config:
    denied = CallboardError("federation request refused", code="federation_failed")
    if original != SSH_COMMAND:
        raise denied
    try:
        config = load_receiver_config(config_path)
    except CallboardError as error:
        raise denied from error
    federation = config.federation
    if federation is None or not any(peer.name == peer_name for peer in federation.peers):
        raise denied
    return config


def _export_directory(
    conn: sqlite3.Connection, machine: str, operation: str, cursor: DirectoryCursor | None
) -> dict[str, object]:
    if operation == DIRECTORY:
        payload = directory_payload(export_local_roster(conn, limit=MAX_ROSTER_ENTRIES + 1))
    else:
        with read_transaction(conn):
            revision = local_roster_revision(conn)
            if cursor is not None and cursor.revision != revision:
                raise ExchangeError(
                    "temporary", "peer directory changed during refresh", code="roster_changed"
                )
            roster = export_local_roster(
                conn, after="" if cursor is None else cursor.after, limit=MAX_ROSTER_ENTRIES + 1
            )
        payload = directory_page_payload(revision, roster)
    pin_machine(conn, machine)
    return payload


def _intake_space(store: Path) -> bool:
    try:
        filesystem = os.statvfs(store)
    except OSError:
        return False
    return filesystem.f_bavail * filesystem.f_frsize >= MIN_INTAKE_DISK_BYTES


@dataclass(frozen=True)
class Inbound:
    config: Config
    federation: Federation
    peer: str
    store: Path
    runtime: Runtime
    deadline: float | None


type IncomingMessage = Direct | GroupSubmission | GroupEvent


@dataclass(frozen=True)
class ScreeningAttempt:
    draft: Message
    recipients: tuple[str, ...]
    origin: Origin
    digest: str


def _reserve_for_screening(
    conn: sqlite3.Connection,
    event: IncomingMessage,
    inbound: Inbound,
    message_id: str,
    *,
    intake_space: bool,
) -> ScreeningAttempt | None:
    post = event if isinstance(event, Direct) else event.post
    request = event.request()
    digest = fingerprint(request)
    recipients: tuple[str, ...]
    with durable_write(conn):
        check_screening_refusal(conn, digest)
        if find_origin(conn, post.origin) is not None:
            return None
        if isinstance(event, Direct):
            target, conversation_id, _ = direct_destination(conn, event)
            recipients = (target.handle,)
        else:
            conversation_id, recipients = group_screening_destination(
                conn, event, inbound.federation.machine
            )
        reserve_intake(conn, request, inbound.peer, has_space=intake_space)
    draft = Message(
        message_id, conversation_id, post.sender, post.body, None, inbound.runtime.clock()
    )
    return ScreeningAttempt(draft, recipients, post.origin, digest)


def _screen_config(inbound: Inbound) -> Config:
    config = inbound.config
    if inbound.deadline is None:
        return config
    remaining = inbound.deadline - time.monotonic() - FEDERATION_BUSY_SECONDS
    if remaining <= 0:
        raise CallboardError("not enough time for receiver screening", code="screening_unavailable")
    return replace(
        config, security=replace(config.security, timeout=min(config.security.timeout, remaining))
    )


def _record_screening_failure(
    conn: sqlite3.Connection, attempt: ScreeningAttempt, outcome: AuditOutcome, *, code: str
) -> None:
    kind: Refusal = "temporary" if code == "screening_unavailable" else "rejected"
    draft = (
        replace(attempt.draft, id=screening_attempt_id(attempt.digest))
        if kind == "rejected"
        else attempt.draft
    )
    with durable_write(conn):
        check_screening_refusal(conn, attempt.digest)
        if find_origin(conn, attempt.origin) is not None:
            return
        insert_audit(conn, draft, attempt.recipients, outcome)
    raise ExchangeError(kind, "receiver screening refused the message", code=code)


def _screen_incoming(
    conn: sqlite3.Connection, attempt: ScreeningAttempt, inbound: Inbound
) -> AuditOutcome | None:
    try:
        result = screen(_screen_config(inbound), None, attempt.draft.body, (), inbound.runtime.env)
    except CallboardError as error:
        code = (
            "screening_input_too_large"
            if error.code == "screening_input_too_large"
            else "screening_unavailable"
        )
        _record_screening_failure(
            conn, attempt, AuditOutcome("error", error_code=error.code), code=code
        )
        return None
    if result.action == "reject":
        _record_screening_failure(
            conn,
            attempt,
            AuditOutcome("reject", result.model, result.score, result.category),
            code="screening_rejected",
        )
    elif result.action == "flag":
        return AuditOutcome("flag", result.model, result.score, result.category)
    return None


def _receive_message(conn: sqlite3.Connection, event: IncomingMessage, inbound: Inbound) -> None:
    message_id = f"cb_{inbound.runtime.token()}"
    has_space = _intake_space(inbound.store)
    attempt = (
        _reserve_for_screening(conn, event, inbound, message_id, intake_space=has_space)
        if inbound.config.security.enabled
        else None
    )
    flag = None if attempt is None else _screen_incoming(conn, attempt, inbound)
    if isinstance(event, Direct):
        receive_direct(
            conn,
            event,
            message_id,
            options=ReceiveOptions(
                now=inbound.runtime.clock(),
                intake_space=has_space,
                flag=flag,
                intake_reserved=attempt is not None,
            ),
        )
    else:
        receive_group(
            conn,
            event,
            GroupReceiver(
                inbound.federation,
                inbound.peer,
                message_id,
                inbound.runtime.clock(),
                intake_space=has_space,
                flag=flag,
                intake_reserved=attempt is not None,
            ),
        )


@dataclass(frozen=True)
class _DescriptionRefusal:
    kind: Refusal
    code: str
    outcome: AuditOutcome
    attempt_id: str


def _screen_description(
    text: str, attempt_key: str, inbound: Inbound
) -> _DescriptionRefusal | None:
    try:
        result = screen(_screen_config(inbound), None, text, (), inbound.runtime.env)
    except CallboardError as error:
        if error.code == "screening_input_too_large":
            return _DescriptionRefusal(
                "rejected",
                "screening_input_too_large",
                AuditOutcome("error", error_code=error.code),
                attempt_key,
            )
        return _DescriptionRefusal(
            "temporary",
            "screening_unavailable",
            AuditOutcome("error", error_code=error.code),
            f"cb_{inbound.runtime.token()}",
        )
    if result.action in ("flag", "reject"):
        return _DescriptionRefusal(
            "rejected",
            "screening_rejected",
            AuditOutcome("reject", result.model, result.score, result.category),
            attempt_key,
        )
    return None


def _description_draft(
    refusal: _DescriptionRefusal,
    conversation_id: str,
    sender: str,
    text: str,
    inbound: Inbound,
) -> Message:
    return Message(refusal.attempt_id, conversation_id, sender, text, None, inbound.runtime.clock())


def _screen_group_edit(
    conn: sqlite3.Connection, event: GroupEdit, inbound: Inbound, *, has_space: bool
) -> bool:
    if (
        not inbound.config.security.enabled
        or event.action != "describe"
        or event.description is None
    ):
        return False
    request = event.request()
    digest = fingerprint(request)
    with durable_write(conn):
        check_screening_refusal(conn, digest)
        target = (
            None
            if prior_change(conn, event.origin) is not None
            else edit_screening_destination(conn, event)
        )
        if target is None:
            return False
        reserve_intake(conn, request, inbound.peer, has_space=has_space)
    refusal = _screen_description(event.description, screening_attempt_id(digest), inbound)
    if refusal is not None:
        draft = _description_draft(
            refusal, target.conversation_id, event.actor, event.description, inbound
        )
        with durable_write(conn):
            check_screening_refusal(conn, digest)
            applied = prior_change(conn, event.origin) is not None
            if not applied:
                insert_audit(conn, draft, target.recipients, refusal.outcome)
        if not applied:
            raise ExchangeError(
                refusal.kind, "receiver screening refused the description", code=refusal.code
            )
    return True


def _receive_group_edit(conn: sqlite3.Connection, event: GroupEdit, inbound: Inbound) -> None:
    has_space = _intake_space(inbound.store)
    intake_reserved = _screen_group_edit(conn, event, inbound, has_space=has_space)
    receive_group(
        conn,
        event,
        GroupReceiver(
            inbound.federation,
            inbound.peer,
            f"cb_{inbound.runtime.token()}",
            inbound.runtime.clock(),
            intake_space=has_space,
            intake_reserved=intake_reserved,
        ),
    )


def _screen_group_metadata(
    conn: sqlite3.Connection, event: GroupMetadata, inbound: Inbound, *, has_space: bool
) -> tuple[bool, bool]:
    if not inbound.config.security.enabled or event.description is None:
        return False, False
    request = event.request()
    attempt_key = screening_attempt_id(fingerprint(request))
    with durable_write(conn):
        target = metadata_screening_destination(conn, event, inbound.federation.machine)
        if target is None:
            return False, False
        reserve_intake(conn, request, inbound.peer, has_space=has_space)
        if screening_refusal(conn, attempt_key) is not None:
            return True, True
    refusal = _screen_description(event.description, attempt_key, inbound)
    if refusal is None:
        return True, False
    draft = _description_draft(
        refusal, target.conversation_id, event.group.home, event.description, inbound
    )
    with durable_write(conn):
        if refusal.kind == "temporary" or screening_refusal(conn, attempt_key) is None:
            insert_audit(conn, draft, target.recipients, refusal.outcome)
    if refusal.kind == "temporary":
        raise ExchangeError("temporary", "receiver screening unavailable", code=refusal.code)
    return True, True


def _receive_group_metadata(
    conn: sqlite3.Connection, event: GroupMetadata, inbound: Inbound
) -> None:
    has_space = _intake_space(inbound.store)
    intake_reserved, description_refused = _screen_group_metadata(
        conn, event, inbound, has_space=has_space
    )
    receive_group(
        conn,
        event,
        GroupReceiver(
            inbound.federation,
            inbound.peer,
            f"cb_{inbound.runtime.token()}",
            inbound.runtime.clock(),
            intake_space=has_space,
            intake_reserved=intake_reserved,
            description_refused=description_refused,
        ),
    )


def _handle_request(inbound: Inbound, request: Request) -> dict[str, object]:
    machine = inbound.federation.machine
    peer = inbound.peer
    event: GroupExchange | Direct | ReadAck | str | None
    cursor = None
    if request.operation == DELIVER_DM:
        event = decode_direct(request.payload, peer, machine)
    elif request.operation == READ_ACK:
        event = decode_read_ack(request.payload, peer, machine)
    elif request.operation in GROUP_OPERATIONS:
        event = decode_group(request, peer, machine)
    elif request.operation == DIRECTORY:
        if request.payload:
            raise ExchangeError("rejected", "invalid directory request", code="invalid_request")
        event = None
    elif request.operation == DIRECTORY_PAGE:
        cursor = decode_directory_cursor(request.payload)
        event = None
    else:
        raise ExchangeError("rejected", "unsupported operation", code="unsupported_operation")
    try:
        with closing(open_receiver_store(inbound.store)) as conn:
            check_machine(conn, machine)
            if isinstance(event, (Direct, GroupSubmission, GroupEvent)):
                _receive_message(conn, event, inbound)
            elif isinstance(event, GroupEdit):
                _receive_group_edit(conn, event, inbound)
            elif isinstance(event, GroupMetadata):
                _receive_group_metadata(conn, event, inbound)
            elif isinstance(event, ReadAck):
                receive_read_ack(conn, peer, event)
            elif event is None:
                return _export_directory(conn, machine, request.operation, cursor)
            elif isinstance(event, str):
                return group_lookup(conn, event, machine)
            else:
                receive_group(
                    conn,
                    event,
                    GroupReceiver(
                        inbound.federation,
                        peer,
                        f"cb_{inbound.runtime.token()}",
                        inbound.runtime.clock(),
                        intake_space=_intake_space(inbound.store),
                    ),
                )
    except (CallboardError, sqlite3.Error) as error:
        raise ExchangeError(
            "temporary", "peer store unavailable", code="store_unavailable"
        ) from error
    return group_accepted(request) if request.operation in GROUP_OPERATIONS else accepted(request)


def _reply(
    frame: bytes,
    peer: str,
    config: Config,
    store: Path,
    runtime: Runtime,
    *,
    deadline: float | None = None,
) -> bytes:
    federation = config.federation
    if federation is None:
        raise CallboardError("configure federation before receiving", code="invalid_config")
    machine = federation.machine
    try:
        request = decode_request(frame, peer)
    except ExchangeError:
        return encode_refusal(machine, "rejected", "invalid_request")
    inbound = Inbound(config, federation, peer, store, runtime, deadline)
    try:
        return encode_response(machine, _handle_request(inbound, request))
    except ExchangeError as error:
        if error.kind in ("rejected", "temporary"):
            return encode_refusal(machine, error.kind, error.code)
        return encode_refusal(machine, "temporary", "invalid_response")


def _receive(args: argparse.Namespace, runtime: Runtime) -> int:
    config = _authorize(args.config, args.peer, runtime.env.get("SSH_ORIGINAL_COMMAND"))
    now = time.monotonic
    deadline = now() + EXCHANGE_SECONDS
    try:
        frame = read_frame(sys.stdin.fileno(), deadline, now=now)
        reply = _reply(frame, args.peer, config, args.store, runtime, deadline=deadline)
        write_frame(sys.stdout.fileno(), reply, deadline, now=now)
    except (ExchangeError, OSError) as error:
        raise CallboardError(
            "federation exchange did not complete", code="federation_failed"
        ) from error
    return 0


def federation(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None:
        raise CallboardError(AS_REFUSED["federation"], code="usage")
    actions = {
        "receive": _receive,
        "sync": _sync,
        "worker": _worker,
        "service": render_service,
        "authorized-key": authorize_key,
    }
    return actions[args.action](args, runtime)
