import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from callboard.cli.presentation import emit
from callboard.errors import CallboardError
from callboard.jsonout import ok_payload
from callboard.models import Runtime
from callboard.paths import checked_directory, open_checked_file, store_path
from callboard.refs import MESSAGE_ID
from callboard.store import (
    _require_private_store,
    connect,
    contains_text,
    open_readonly,
    read_transaction,
    redact_message,
    redaction_inventory,
    redaction_scan,
    validate_store_sidecars,
)
from callboard.trace import FILE_LIMIT, FILE_NAME, OLD_NAME, open_private


def _preview(path: Path, message_id: str) -> dict[str, object]:
    conn = open_readonly(path)
    if conn is None:
        raise CallboardError("message not found", code="message_not_found")
    with closing(conn), read_transaction(conn):
        return redaction_inventory(conn, message_id)


def _require_message(path: Path, message_id: str) -> None:
    probe = open_readonly(path)
    if probe is None:
        raise CallboardError("message not found", code="message_not_found")
    with closing(probe), read_transaction(probe):
        if probe.execute("SELECT 1 FROM messages WHERE id = ?", (message_id,)).fetchone() is None:
            raise CallboardError("message not found", code="message_not_found")


def _trace_scan(directory: Path, needle: str) -> tuple[int, int]:
    matches = unknown = 0
    for name in (FILE_NAME, OLD_NAME):
        try:
            fd = open_private(directory / name, os.O_RDONLY)
        except FileNotFoundError:
            continue
        except OSError:
            unknown += 1
            continue
        try:
            with os.fdopen(fd, "rb") as handle:
                if os.fstat(handle.fileno()).st_size > FILE_LIMIT * 2:
                    unknown += 1
                    continue
                data = handle.read(FILE_LIMIT * 2 + 1)
                if len(data) > FILE_LIMIT * 2:
                    unknown += 1
                    data = data[: FILE_LIMIT * 2].rsplit(b"\n", 1)[0]
                for line in data.splitlines():
                    try:
                        matches += int(contains_text(json.loads(line), needle))
                    except (ValueError, UnicodeDecodeError):
                        unknown += 1
                        break
        except OSError:
            unknown += 1
    return matches, unknown


def _apply_fields(
    applied: bool | None, outcome: str, changed: bool | None, verification: object
) -> dict[str, object]:
    return {
        "mode": "apply",
        "applied": applied,
        "outcome": outcome,
        "changed_this_run": changed,
        "verification": verification,
    }


def _unknown_apply_fields(args: argparse.Namespace) -> dict[str, object]:
    if not args.apply:
        return {}
    fields = _apply_fields(None, "unknown", None, "unavailable")
    if args.acknowledge_maintenance:
        fields["maintenance"] = "operator_attested"
    return fields


def redact(args: argparse.Namespace, runtime: Runtime) -> int:
    try:
        return _redact(args, runtime)
    except CallboardError as error:
        if args.apply and args.acknowledge_maintenance:
            error.extra.setdefault("maintenance", "operator_attested")
        if args.apply and "applied" not in error.extra:
            raise CallboardError(
                str(error),
                code=error.code,
                extra={**_apply_fields(False, "not_applied", False, "not_started"), **error.extra},
                warnings=error.warnings,
            ) from error
        raise
    except (sqlite3.Error, OSError) as error:
        extra = _unknown_apply_fields(args)
        raise CallboardError(
            "cannot access store", code="store_unavailable", extra=extra
        ) from error
    except KeyboardInterrupt as error:
        extra = _unknown_apply_fields(args)
        raise CallboardError("redaction interrupted", code="interrupted", extra=extra) from error
    except Exception as error:
        extra = _unknown_apply_fields(args)
        raise CallboardError("redaction failed", code="internal_error", extra=extra) from error


def _redact(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.apply != args.acknowledge_maintenance:
        raise CallboardError("apply requires maintenance acknowledgement", code="usage")
    if MESSAGE_ID.fullmatch(args.message_id) is None:
        raise CallboardError("invalid message id", code="usage")
    path = store_path(runtime.env)
    try:
        with checked_directory(path.parent) as directory:
            _require_private_store(directory)
            fd = open_checked_file(directory, path.name, os.O_RDONLY, private=True)
            os.close(fd)
            validate_store_sidecars(directory, path.name)
    except FileNotFoundError as error:
        raise CallboardError("message not found", code="message_not_found") from error
    except (OSError, ValueError) as error:
        raise CallboardError("cannot access private store", code="store_unavailable") from error
    if not args.apply:
        preview = _preview(path, args.message_id)
        peers = preview["peer_locations"]
        locations = ",".join(peers) if isinstance(peers, list) and peers else "none recorded"
        if (
            peers is None
            or preview["peer_locations_unknown"]
            or preview["peer_locations_truncated"]
        ):
            locations += " (incomplete)"
        emit(
            ok_payload({"mode": "preview", **preview}),
            [
                (
                    f"preview: messages 1; queued payloads {preview['queued_payloads']}; "
                    f"attachments {preview['attachments']}; "
                    f"recorded notifications {preview['recorded_notifications']}; "
                    f"unconfirmed notifications {preview['unconfirmed_notifications']}; "
                    f"peer locations {locations}; already redacted {preview['already_redacted']}; no changes made"
                )
            ],
            json_mode=args.json,
        )
        return 0
    _require_message(path, args.message_id)
    with closing(connect(path)) as conn:
        try:
            original, canceled = redact_message(
                conn,
                args.message_id,
                runtime.clock(),
            )
        except KeyboardInterrupt as error:
            try:
                if conn.in_transaction:
                    conn.rollback()
                applied = bool(redaction_inventory(conn, args.message_id)["already_redacted"])
            except (Exception, KeyboardInterrupt) as recheck_error:
                raise CallboardError(
                    "redaction interrupted; audit recheck unavailable",
                    code="interrupted",
                    extra=_apply_fields(None, "unknown", None, "unavailable"),
                ) from recheck_error
            raise CallboardError(
                "redaction interrupted; inspect the audit before retrying",
                code="interrupted",
                extra=_apply_fields(
                    applied,
                    "unknown" if applied else "not_applied",
                    None if applied else False,
                    "unavailable",
                ),
            ) from error
        try:
            with read_transaction(conn):
                current = redaction_inventory(conn, args.message_id)
                if original:
                    messages, payloads, limited = redaction_scan(conn, args.message_id, original)
                else:
                    messages = payloads = 0
                    limited = False
            matches, unknown = _trace_scan(path.parent, original) if original else (0, 0)
        except KeyboardInterrupt as error:
            raise CallboardError(
                "redaction applied; verification interrupted",
                code="interrupted",
                extra=_apply_fields(
                    True,
                    "already_redacted" if original is None else "committed_now",
                    original is not None,
                    "unavailable",
                ),
            ) from error
        except Exception as error:
            raise CallboardError(
                "redaction applied; verification unavailable",
                code="store_unavailable",
                extra=_apply_fields(
                    True,
                    "already_redacted" if original is None else "committed_now",
                    original is not None,
                    "unavailable",
                ),
            ) from error
    partial = (
        original is None
        or original == ""
        or messages > 0
        or payloads > 0
        or matches > 0
        or unknown > 0
        or current["queued_payloads"] != 0
        or not current["tombstone"]
        or bool(current["notifications_in_flight"])
        or bool(current["recorded_notifications"])
        or bool(current["pending_notifications"])
        or bool(current["unconfirmed_notifications"])
        or bool(current["previously_unconfirmed_notifications"])
        or bool(current["recorded_peer_deliveries"])
        or bool(current["failed_peer_deliveries"])
        or bool(current["unconfirmed_peer_deliveries"])
        or bool(current["accepted_peer_submissions"])
        or bool(current["failed_peer_submissions"])
        or bool(current["forwarded_peer_deliveries"])
        or bool(current["failed_peer_reports"])
        or bool(current["peer_locations"])
        or bool(current["dependent_payloads_waiting"])
        or bool(current["previously_canceled_payloads"])
        or bool(current["peer_locations_truncated"])
        or bool(current["peer_locations_unknown"])
        or limited
    )
    fields = {
        "mode": "apply",
        "maintenance": "operator_attested",
        "applied": True,
        "outcome": "already_redacted" if original is None else "committed_now",
        "changed_this_run": original is not None,
        "already_redacted": original is None,
        "queued_canceled": canceled,
        "verification": {
            "tombstone": current["tombstone"],
            "queued_payloads": current["queued_payloads"],
            "original_scan": "not_repeated"
            if original is None
            else "unavailable"
            if not original
            else "partial"
            if limited
            else "complete",
            "scan_limited": limited if original else None,
            "message_matches": messages if original else None,
            "payload_matches": payloads if original else None,
            "trace_matches": matches if original else None,
            "trace_unknown": unknown if original else None,
            "trace_scan": "point_in_time" if original else "unavailable",
            "external_copies": "unknown",
            "physical_storage": "not_scanned",
            "derivative_prefixes": "not_scanned",
        },
        "attachments": current["attachments"],
        "recorded_notifications": current["recorded_notifications"],
        "notifications_in_flight": current["notifications_in_flight"],
        "pending_notifications": current["pending_notifications"],
        "unconfirmed_notifications": current["unconfirmed_notifications"],
        "previously_unconfirmed_notifications": current["previously_unconfirmed_notifications"],
        "recorded_peer_deliveries": current["recorded_peer_deliveries"],
        "failed_peer_deliveries": current["failed_peer_deliveries"],
        "unconfirmed_peer_deliveries": current["unconfirmed_peer_deliveries"],
        "accepted_peer_submissions": current["accepted_peer_submissions"],
        "failed_peer_submissions": current["failed_peer_submissions"],
        "forwarded_peer_deliveries": current["forwarded_peer_deliveries"],
        "failed_peer_reports": current["failed_peer_reports"],
        "dependent_payloads_waiting": current["dependent_payloads_waiting"],
        "peer_locations": current["peer_locations"],
        "peer_locations_as_of": current["peer_locations_as_of"],
        "peer_locations_truncated": current["peer_locations_truncated"],
        "peer_locations_unknown": current["peer_locations_unknown"],
        "previously_canceled_payloads": current["previously_canceled_payloads"],
    }
    if partial:
        peers = current["peer_locations"]
        locations = ",".join(peers) if isinstance(peers, list) and peers else "none recorded"
        if (
            peers is None
            or current["peer_locations_unknown"]
            or current["peer_locations_truncated"]
        ):
            locations += " (incomplete)"
        scan = "; original-content scan not repeated" if original is None else ""
        mutation = "already redacted" if original is None else "redaction applied"
        raise CallboardError(
            f"{mutation}; maintenance operator-attested; verification partial; queued payloads {current['queued_payloads']}; "
            f"notifications {current['recorded_notifications']}; "
            f"peer deliveries {current['recorded_peer_deliveries']}; "
            f"dependent payloads waiting {current['dependent_payloads_waiting']}; "
            f"attachments {current['attachments']}; peer locations {locations}{scan}; "
            f"pending notifications {current['pending_notifications']}; "
            f"unconfirmed notifications {current['unconfirmed_notifications']}; "
            f"previously unconfirmed notifications {current['previously_unconfirmed_notifications']}; "
            f"failed peer deliveries {current['failed_peer_deliveries']}; "
            f"unconfirmed peer deliveries {current['unconfirmed_peer_deliveries']}; "
            f"accepted submissions {current['accepted_peer_submissions']}; "
            f"failed submissions {current['failed_peer_submissions']}; "
            f"forwarded deliveries {current['forwarded_peer_deliveries']}; "
            f"failed peer reports {current['failed_peer_reports']}; "
            f"scan {'not_repeated' if original is None else 'unavailable' if not original else 'partial' if limited else 'complete'}; "
            f"message matches {messages if original else None}; payload matches {payloads if original else None}; "
            f"trace matches {matches if original else None}; trace unknown {unknown if original else None}",
            code="store_unavailable",
            extra=fields,
        )
    emit(
        ok_payload(fields),
        [
            (
                f"redaction applied; maintenance operator-attested; queued payloads canceled {canceled}; "
                f"attachments {current['attachments']}; local message and queue verified; "
                "external copies unknown"
            )
        ],
        json_mode=args.json,
    )
    return 0
