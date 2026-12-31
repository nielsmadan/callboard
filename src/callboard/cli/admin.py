import argparse
import os
import select
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO

from callboard.cli.deletion import admin_delete, admin_deletion
from callboard.cli.presentation import emit
from callboard.cli.recovery import recovery_candidates
from callboard.cli.redaction import redact
from callboard.cli.rendering import (
    admin_messages_json,
    admin_messages_lines,
    audit_json,
    audit_line,
    message_update_json,
    summary_json,
    summary_lines,
    watch_message_line,
    watch_snapshot_line,
)
from callboard.errors import CallboardError
from callboard.jsonout import ok_payload, render
from callboard.models import ADMIN_STATUS_LIMIT, Batch, Page, Runtime, Snapshot, StatusBatch
from callboard.observe import (
    FeedRevision,
    batch,
    message_statuses,
    page,
    snapshot,
    snapshot_with_fingerprint,
    status_changes,
)
from callboard.observe import audit as audit_of
from callboard.paths import attachments_dir, store_path
from callboard.store import open_readonly


def _snapshot_fields(path: Path, found: Snapshot) -> dict[str, object]:
    payload: dict[str, object] = {
        "store": str(path),
        "cursor": found.cursor,
        "conversations": [summary_json(summary) for summary in found.conversations],
    }
    if found.status_cursor is not None:
        payload["status_cursor"] = found.status_cursor
    if found.other_conversations is not None:
        payload["other_conversations"] = found.other_conversations
    return payload


def audit(args: argparse.Namespace, runtime: Runtime) -> int:
    path = store_path(runtime.env)
    conn = open_readonly(path)
    events = []
    if conn is not None:
        with closing(conn):
            events = audit_of(conn, args.limit)
    emit(
        ok_payload({"store": str(path), "events": [audit_json(event) for event in events]}),
        [audit_line(event) for event in events] or ["no screening events"],
        json_mode=args.json,
    )
    return 0


def conversations(args: argparse.Namespace, runtime: Runtime) -> int:
    path = store_path(runtime.env)
    conn = open_readonly(path)
    if conn is None:
        found = EMPTY
    else:
        with closing(conn):
            found = snapshot(conn, include_archived=args.include_archived)
    emit(
        ok_payload(_snapshot_fields(path, found)),
        summary_lines(found.conversations),
        json_mode=args.json,
    )
    return 0


def _older(conversation_id: str, found: Page, limit: int) -> list[str]:
    if not found.more:
        return []
    command = f"callboard admin history {conversation_id} --limit {limit}"
    return [f"older messages: {command} --before {found.messages[0].seq}"]


def _missing_conversation(conversation_id: str) -> CallboardError:
    return CallboardError(
        f"no conversation {conversation_id}; callboard admin conversations"
        " --include-archived lists them",
        code="conversation_not_found",
    )


def history(args: argparse.Namespace, runtime: Runtime) -> int:
    path = store_path(runtime.env)
    conn = open_readonly(path)
    found = None
    if conn is not None:
        with closing(conn):
            found = page(
                conn,
                args.conversation_id,
                before=args.before,
                limit=args.limit,
                include_summary=args.json and not args.messages_only,
            )
    if found is None:
        raise _missing_conversation(args.conversation_id)
    directory = attachments_dir(runtime.env)
    current = found.conversation_id
    fields: dict[str, object] = {
        "store": str(path),
        "messages": admin_messages_json(found.messages, found.files, directory),
        "more": found.more,
    }
    if found.summary is not None:
        fields["conversation"] = summary_json(found.summary)
    empty = f"no messages in {current}"
    if args.before is not None:
        empty += f" before {args.before}"
    lines = admin_messages_lines(found.messages, found.files, directory) or [empty]
    emit(ok_payload(fields), [*lines, *_older(current, found, args.limit)], json_mode=args.json)
    return 0


def message_status(args: argparse.Namespace, runtime: Runtime) -> int:
    if len(args.message_ids) > ADMIN_STATUS_LIMIT:
        raise CallboardError(f"at most {ADMIN_STATUS_LIMIT} message ids", code="usage")
    path = store_path(runtime.env)
    conn = open_readonly(path)
    updates = None
    if conn is not None:
        with closing(conn):
            updates = message_statuses(conn, args.conversation_id, args.message_ids)
    if updates is None:
        raise _missing_conversation(args.conversation_id)
    print(render(ok_payload({"updates": [message_update_json(item) for item in updates]})))
    return 0


WATCH_BUSY_TIMEOUT_SECONDS = 1.0
BUSY_GIVE_UP_SECONDS = 30.0
EMPTY = Snapshot(0, ())

type Identity = tuple[int, int]


@dataclass(frozen=True)
class Seams:
    wait: Callable[[float], bool]
    write: Callable[[str], None]
    stat: Callable[[Path], Identity | None]
    open_store: Callable[[Path], sqlite3.Connection | None]
    clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Formats:
    snapshot: Callable[[Snapshot, Identity | None], Sequence[str]]
    batch: Callable[[Batch], Sequence[str]]
    snapshot_replaces_batch: bool = True
    statuses: Callable[[int, StatusBatch], Sequence[str]] | None = None


UNSYNCED = FeedRevision("", frozenset())


@dataclass
class _Feed:
    chats_only: bool = False
    conn: sqlite3.Connection | None = None
    identity: Identity | None = None
    live: bool | None = None
    synced: bool = False
    cursor: int = 0
    scanned: int = 0
    status_cursor: int = 0
    revision: FeedRevision = UNSYNCED
    data_version: int = -1
    stale: bool = True

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
        self.conn = None
        self.synced = False


def _data_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA data_version").fetchone()[0])


def _show(lines: Sequence[str], seams: Seams) -> None:
    for line in lines:
        seams.write(line)


def _resync(feed: _Feed, conn: sqlite3.Connection, formats: Formats, seams: Seams) -> None:
    version = _data_version(conn)
    current, found = snapshot_with_fingerprint(conn, chats_only=feed.chats_only)
    _show(formats.snapshot(current, feed.identity), seams)
    feed.live, feed.synced, feed.stale = True, True, True
    feed.cursor, feed.revision, feed.data_version = current.cursor, found, version
    feed.scanned = current.cursor
    feed.status_cursor = current.status_cursor or 0


def _reopen(feed: _Feed, path: Path, seams: Seams) -> None:
    identity = seams.stat(path)
    if identity != feed.identity:
        feed.close()
        feed.identity = identity
    if feed.conn is None and identity is not None:
        feed.conn = seams.open_store(path)


def _tick(feed: _Feed, path: Path, formats: Formats, seams: Seams) -> bool:
    _reopen(feed, path, seams)
    conn = feed.conn
    if conn is None:
        if feed.live is not False:
            empty = replace(EMPTY, other_conversations=False) if feed.chats_only else EMPTY
            _show(formats.snapshot(empty, None), seams)
            feed.live = False
        return False
    if not feed.synced:
        _resync(feed, conn, formats, seams)
        return False
    version = _data_version(conn)
    if not feed.stale and version == feed.data_version:
        return False
    found, current = batch(
        conn,
        feed.scanned,
        known_archived=feed.revision.archived_ids,
        chats_only=feed.chats_only,
    )
    if current.structure != feed.revision.structure and formats.snapshot_replaces_batch:
        feed.synced = False
        _resync(feed, conn, formats, seams)
        return False
    changed = (
        status_changes(conn, feed.status_cursor, found, chats_only=feed.chats_only)
        if formats.statuses is not None
        else None
    )
    if current.structure != feed.revision.structure:
        shown = replace(snapshot(conn, chats_only=feed.chats_only), cursor=found.cursor)
        _show(formats.snapshot(shown, feed.identity), seams)
    if found.messages:
        feed.cursor = found.cursor
    if found.messages or found.touched:
        _show(formats.batch(replace(found, cursor=feed.cursor)), seams)
    full = found.full
    if formats.statuses is not None and changed is not None:
        if changed.updates:
            _show(formats.statuses(feed.cursor, changed), seams)
        feed.status_cursor = changed.revision
        full = full or changed.full
    feed.scanned, feed.revision = found.scanned, current
    feed.data_version, feed.stale = version, full
    return full


def _busy(error: BaseException) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(error, sqlite3.OperationalError) and code is not None:
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return (
        isinstance(error, CallboardError) and error.__cause__ is not None and _busy(error.__cause__)
    )


def _stuck(path: Path) -> CallboardError:
    return CallboardError(
        f"store {path} stayed busy for {BUSY_GIVE_UP_SECONDS:g} seconds", code="store_unavailable"
    )


def stream(
    path: Path, interval: float, formats: Formats, seams: Seams, *, chats_only: bool = False
) -> int:
    feed = _Feed(chats_only)
    busy_since: float | None = None
    try:
        while True:
            try:
                full = _tick(feed, path, formats, seams)
                busy_since = None
            except (sqlite3.OperationalError, CallboardError) as error:
                if not _busy(error):
                    raise
                busy_since = seams.clock() if busy_since is None else busy_since
                if seams.clock() - busy_since >= BUSY_GIVE_UP_SECONDS:
                    raise _stuck(path) from error
                full = False
            if not seams.wait(0 if full else interval):
                return 0
    finally:
        feed.close()


def sleep_wait(seconds: float) -> bool:
    time.sleep(seconds)
    return True


def stdin_wait(stdin: TextIO | None) -> Callable[[float], bool]:
    try:
        descriptor = None if stdin is None or stdin.isatty() else stdin.fileno()
    except (OSError, ValueError):
        descriptor = None
    if descriptor is None:
        return sleep_wait
    fd = descriptor

    def wait(seconds: float) -> bool:
        try:
            ready, _, _ = select.select([fd], [], [], seconds)
            return not ready or os.read(fd, 4096) != b""
        except OSError:
            return False

    return wait


def print_line(line: str) -> None:
    print(line, flush=True)


def file_identity(path: Path) -> Identity | None:
    try:
        found = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise CallboardError(
            f"cannot stat store {path}: {error}", code="store_unavailable"
        ) from error
    return (found.st_dev, found.st_ino)


def open_watched(path: Path) -> sqlite3.Connection | None:
    return open_readonly(path, WATCH_BUSY_TIMEOUT_SECONDS)


def json_formats(path: Path, directory: Path) -> Formats:
    def snapshot_lines(found: Snapshot, identity: Identity | None) -> list[str]:
        fields = _snapshot_fields(path, found)
        fields["store_identity"] = f"{identity[0]}:{identity[1]}" if identity is not None else None
        return [render(ok_payload({"event": "snapshot", **fields}))]

    def batch_lines(found: Batch) -> list[str]:
        fields = {
            "event": "messages",
            "cursor": found.cursor,
            "messages": admin_messages_json(found.messages, found.files, directory),
            "conversations": [summary_json(summary) for summary in found.touched],
        }
        return [render(ok_payload(fields))]

    def status_lines(cursor: int, found: StatusBatch) -> list[str]:
        fields = {
            "event": "message_status",
            "cursor": cursor,
            "status_cursor": found.revision,
            "updates": [message_update_json(item) for item in found.updates],
        }
        return [render(ok_payload(fields))]

    return Formats(snapshot_lines, batch_lines, statuses=status_lines)


def text_formats(path: Path) -> Formats:
    return Formats(
        lambda found, _: [watch_snapshot_line(path, found)],
        lambda found: [watch_message_line(item) for item in found.messages],
        snapshot_replaces_batch=False,
    )


def watch(args: argparse.Namespace, runtime: Runtime) -> int:
    path = store_path(runtime.env)
    formats = json_formats(path, attachments_dir(runtime.env)) if args.json else text_formats(path)
    seams = Seams(stdin_wait(sys.stdin), print_line, file_identity, open_watched)
    return stream(path, args.interval, formats, seams, chats_only=args.chats_only)


ACTIONS: Mapping[str, Callable[[argparse.Namespace, Runtime], int]] = {
    "redact": redact,
    "delete": admin_delete,
    "deletion": admin_deletion,
    "audit": audit,
    "conversations": conversations,
    "history": history,
    "message-status": message_status,
    "watch": watch,
    "recovery-candidates": recovery_candidates,
}

AS_ACCEPTED = frozenset({"recovery-candidates"})


def admin(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None and args.action not in AS_ACCEPTED:
        raise CallboardError("admin commands take no --as", code="usage")
    return ACTIONS[args.action](args, runtime)
