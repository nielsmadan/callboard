import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from time import time
from typing import Literal, assert_never, cast

from callboard.errors import CallboardError
from callboard.federation_wire import DELIVER_DM, READ_ACK, Origin, ReadAck, decode_origin
from callboard.group_wire import (
    GROUP_CHANGE,
    GROUP_EDIT,
    GROUP_EVENT,
    GROUP_METADATA,
    GROUP_READ,
    GROUP_REPORT,
    GROUP_SUBMIT,
    MEMBERSHIP_ENDED_UNCONFIRMED,
    MESSAGE_DELETED,
    MESSAGE_DELETED_UNCONFIRMED,
    EditAction,
    GroupKey,
    GroupMembership,
    GroupMetadata,
    GroupRead,
    GroupReport,
    wire_name,
)
from callboard.models import Delivery, DeliveryState
from callboard.store import durable_write, screening_refusal
from callboard.transport import ExchangeError, Request, encode_request

MAX_PENDING_WORK = 50_000
MAX_PENDING_BYTES = 256 * 1024 * 1024
MAX_RELAY_WORK = 8_192
MAX_RELAY_BYTES = 64 * 1024 * 1024
INTAKE_WINDOW_SECONDS = 60
MAX_INTAKE_WORK = 4_096
MAX_INTAKE_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class StoredOrigin:
    message_id: str
    fingerprint: str


@dataclass(frozen=True)
class DeliveryKey:
    message_id: str
    recipient: str


@dataclass(frozen=True)
class Work:
    seq: int
    request: Request
    delivery: DeliveryKey | None
    parent_state: DeliveryState | None
    submission: str | None


@dataclass(frozen=True)
class MembershipRejection:
    id: str
    action: str
    group: str
    target: str
    error: str


def _rejection_group_name(conn: sqlite3.Connection, group: Mapping[str, str]) -> str:
    row = conn.execute(
        "SELECT conversation_id FROM group_instances WHERE id = ?", (group["id"],)
    ).fetchone()
    return (
        str(row["conversation_id"]) if row is not None else f"group:{group['home']}/{group['name']}"
    )


def membership_rejection(
    conn: sqlite3.Connection, work: Work, error: str
) -> MembershipRejection | None:
    if work.request.operation != GROUP_CHANGE:
        return None
    payload = work.request.payload
    origin = decode_origin(payload["origin"])
    group = cast(dict[str, str], payload["group"])
    return MembershipRejection(
        origin.id,
        cast(str, payload["action"]),
        _rejection_group_name(conn, group),
        cast(str, payload["target"]),
        error,
    )


@dataclass(frozen=True)
class EditRejection:
    id: str
    action: EditAction
    group: str
    error: str
    name: str | None = None


def edit_rejection(conn: sqlite3.Connection, work: Work, error: str) -> EditRejection | None:
    if work.request.operation != GROUP_EDIT:
        return None
    payload = work.request.payload
    origin = decode_origin(payload["origin"])
    group = cast(dict[str, str], payload["group"])
    conversation_id = _rejection_group_name(conn, group)
    raw_action = payload["action"]
    action: EditAction
    if raw_action == "rename":
        action = "rename"
    elif raw_action == "describe":
        action = "describe"
    else:
        raise CallboardError(f"unexpected group edit action '{raw_action}'", code="internal_error")
    raw_name = payload.get("name")
    name = (
        f"{group['home']}/{raw_name}" if action == "rename" and isinstance(raw_name, str) else None
    )
    return EditRejection(origin.id, action, conversation_id, error, name)


@dataclass(frozen=True)
class MetadataRejection:
    group: str
    name: str
    error: str


def metadata_rejection(
    conn: sqlite3.Connection, work: Work, error: str
) -> MetadataRejection | None:
    if work.request.operation != GROUP_METADATA:
        return None
    payload = work.request.payload
    group = cast(dict[str, str], payload["group"])
    return MetadataRejection(
        _rejection_group_name(conn, group),
        cast(str, payload["name"]),
        error,
    )


def find_origin(conn: sqlite3.Connection, origin: Origin) -> StoredOrigin | None:
    row = conn.execute(
        "SELECT message_id, fingerprint FROM message_origins WHERE machine = ? AND wire_id = ?",
        (origin.machine, origin.id),
    ).fetchone()
    return None if row is None else StoredOrigin(row["message_id"], row["fingerprint"])


def screening_attempt_id(digest: str) -> str:
    return f"wire:{digest}"


def check_screening_refusal(conn: sqlite3.Connection, digest: str) -> None:
    code = screening_refusal(conn, screening_attempt_id(digest))
    if code is not None:
        raise ExchangeError("rejected", "receiver screening refused the message", code=code)


def message_origin(conn: sqlite3.Connection, message_id: str) -> Origin | None:
    row = conn.execute(
        "SELECT machine, wire_id FROM message_origins WHERE message_id = ?", (message_id,)
    ).fetchone()
    return None if row is None else Origin(row["machine"], row["wire_id"])


def record_origin(
    conn: sqlite3.Connection,
    origin: Origin,
    message_id: str,
    fingerprint: str,
    *,
    relay_peer: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint, relay_peer)"
        " VALUES (?, ?, ?, ?, ?)",
        (origin.machine, origin.id, message_id, fingerprint, relay_peer),
    )


def _payload_json(request: Request) -> str:
    return json.dumps(request.payload, separators=(",", ":"))


def reserve_intake(
    conn: sqlite3.Connection, request: Request, peer: str, *, has_space: bool = True
) -> None:
    if not has_space:
        raise ExchangeError(
            "temporary", "federation intake is low on space", code="intake_capacity"
        )
    row = conn.execute(
        "SELECT intake_window, intake_count, intake_bytes FROM federation_capacity WHERE id = 1"
    ).fetchone()
    window = int(time()) // INTAKE_WINDOW_SECONDS
    same_window = window == row["intake_window"]
    count = 1 + (row["intake_count"] if same_window else 0)
    size = len(_payload_json(request)) + len(peer) + (row["intake_bytes"] if same_window else 0)
    if count > MAX_INTAKE_WORK or size > MAX_INTAKE_BYTES:
        raise ExchangeError("temporary", "federation intake is at capacity", code="intake_capacity")
    conn.execute(
        """UPDATE federation_capacity SET intake_window = ?, intake_count = ?, intake_bytes = ?
           WHERE id = 1""",
        (window, count, size),
    )


@dataclass(frozen=True)
class _QueuedRequest:
    peer: str
    request: Request
    delivery: DeliveryKey | None = None
    submission: str | None = None
    relay: bool = False


def _insert_work(conn: sqlite3.Connection, work: _QueuedRequest, payload: str) -> None:
    delivery = work.delivery
    if delivery is not None:
        conn.execute(
            "INSERT INTO federation_deliveries (message_id, recipient, peer, state)"
            " VALUES (?, ?, ?, 'queued')",
            (delivery.message_id, delivery.recipient, work.peer),
        )
    conn.execute(
        "INSERT INTO federation_outbox (peer, operation, payload, message_id, recipient, submission, relay)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            work.peer,
            work.request.operation,
            payload,
            None if delivery is None else delivery.message_id,
            None if delivery is None else delivery.recipient,
            work.submission,
            work.relay,
        ),
    )


def _enqueue(conn: sqlite3.Connection, machine: str, work: _QueuedRequest) -> None:
    encode_request(machine, work.request.operation, work.request.payload)
    payload = _payload_json(work.request)
    pending = conn.execute(
        "SELECT pending_count, pending_bytes, relay_count, relay_bytes FROM federation_capacity"
        " WHERE id = 1"
    ).fetchone()
    count, size, max_count, max_size = (
        (pending["relay_count"], pending["relay_bytes"], MAX_RELAY_WORK, MAX_RELAY_BYTES)
        if work.relay
        else (
            pending["pending_count"],
            pending["pending_bytes"],
            MAX_PENDING_WORK,
            MAX_PENDING_BYTES,
        )
    )
    if count >= max_count or size + len(payload) > max_size:
        raise CallboardError(
            "federation outbox is at capacity; sync peers and retry", code="outbox_capacity"
        )
    _insert_work(conn, work, payload)


def enqueue(
    conn: sqlite3.Connection,
    machine: str,
    peer: str,
    request: Request,
    delivery: DeliveryKey | None = None,
    *,
    submission: str | None = None,
) -> None:
    _enqueue(conn, machine, _QueuedRequest(peer, request, delivery, submission))


def enqueue_relay(
    conn: sqlite3.Connection,
    machine: str,
    peer: str,
    request: Request,
    delivery: DeliveryKey | None = None,
) -> None:
    _enqueue(conn, machine, _QueuedRequest(peer, request, delivery, relay=True))


def cancel_group_metadata(conn: sqlite3.Connection, group: GroupKey, peer: str) -> None:
    conn.execute(
        """DELETE FROM federation_outbox
           WHERE peer = ? AND operation = 'group_metadata'
             AND json_extract(payload, '$.group.id') = ?""",
        (peer, group.id),
    )


def enqueue_metadata(
    conn: sqlite3.Connection,
    machine: str,
    peer: str,
    metadata: GroupMetadata,
    *,
    lane: Literal["normal", "relay", "progress"] = "normal",
) -> None:
    request = metadata.request()
    encode_request(machine, request.operation, request.payload)
    cancel_group_metadata(conn, metadata.group, peer)
    if lane == "progress":
        enqueue_progress(conn, machine, peer, request)
    elif lane == "relay":
        enqueue_relay(conn, machine, peer, request)
    elif lane == "normal":
        enqueue(conn, machine, peer, request)
    else:
        assert_never(lane)


def enqueue_progress(conn: sqlite3.Connection, machine: str, peer: str, request: Request) -> None:
    encode_request(machine, request.operation, request.payload)
    _insert_work(conn, _QueuedRequest(peer, request), _payload_json(request))


def enqueue_reads(
    conn: sqlite3.Connection, message_ids: Sequence[str], recipient: str, now: str
) -> None:
    if not message_ids:
        return
    rows = conn.execute(
        """SELECT o.machine, o.wire_id, o.relay_peer, local.value AS local_machine,
                  g.id AS group_id, g.home, g.name, g.version, o.message_id
           FROM json_each(?) AS ids
           JOIN message_origins AS o ON o.message_id = ids.value
           JOIN meta AS local ON local.key = 'federation_machine'
           LEFT JOIN group_posts AS p ON p.message_id = o.message_id
           LEFT JOIN group_instances AS g ON g.id = p.instance_id
           WHERE o.relay_peer IS NOT NULL AND (g.id IS NULL OR p.position IS NOT NULL)""",
        (json.dumps(message_ids),),
    )
    for row in rows:
        origin = Origin(row["machine"], row["wire_id"])
        machine = row["local_machine"]
        reader = f"{machine}/{recipient}"
        if row["group_id"] is None:
            enqueue_progress(
                conn, machine, row["relay_peer"], ReadAck(origin, reader, now).request()
            )
        elif row["home"] == machine:
            report_group_delivery(conn, DeliveryKey(row["message_id"], recipient))
        else:
            group = GroupKey(row["home"], row["name"], row["group_id"], row["version"])
            enqueue_progress(
                conn, machine, group.home, GroupRead(group, origin, reader, now).request()
            )


def next_work(
    conn: sqlite3.Connection,
    peer: str,
    attempted: Sequence[int],
    *,
    receipts: bool | None = None,
    skip_operations: Collection[str] = (),
) -> Work | None:
    lane = ""
    if receipts is not None:
        operator = "IN" if receipts else "NOT IN"
        lane = f"AND q.operation {operator} ('{READ_ACK}', '{GROUP_READ}', '{GROUP_REPORT}')"
    skipped = (
        "AND q.operation NOT IN (SELECT value FROM json_each(:skip))" if skip_operations else ""
    )
    params: dict[str, object] = {"peer": peer, "attempted": json.dumps(list(attempted))}
    if skip_operations:
        params["skip"] = json.dumps(sorted(skip_operations))
    row = conn.execute(
        f"""SELECT q.*, coalesce(parent.state, pending.submission) AS parent_state
           FROM federation_outbox AS q
           LEFT JOIN messages AS m ON m.id = coalesce(q.message_id, q.submission)
           LEFT JOIN federation_deliveries AS parent
             ON parent.message_id = m.parent_id AND parent.recipient = q.recipient
           LEFT JOIN group_posts AS pending
             ON q.submission IS NOT NULL AND pending.message_id = m.parent_id
           WHERE q.peer = :peer {lane} {skipped}
             AND q.seq NOT IN (SELECT value FROM json_each(:attempted))
             AND (q.operation != 'group_event' OR q.message_id IS NULL OR NOT EXISTS (
               SELECT 1 FROM group_posts AS post
               JOIN group_audience AS a ON a.message_id = post.message_id AND a.handle = q.recipient
               JOIN federation_outbox AS grant ON grant.peer = q.peer
                 AND grant.operation = 'group_membership' AND json_extract(grant.payload, '$.active') = 1
                 -- Unary plus removes column affinity for the grant expression index.
                 AND json_extract(grant.payload, '$.group.id') = +post.instance_id
                 AND json_extract(grant.payload, '$.recipient') = +q.recipient
                 AND json_extract(grant.payload, '$.revision') = +a.revision
               WHERE post.message_id = q.message_id
             ))
             AND (q.operation != 'group_metadata' OR NOT EXISTS (
               SELECT 1 FROM federation_outbox AS grant
               WHERE grant.peer = q.peer
                 AND grant.operation = 'group_membership'
                 AND json_extract(grant.payload, '$.active') = 1
                 AND json_extract(grant.payload, '$.group.id') = json_extract(q.payload, '$.group.id')
                 AND +grant.deferrals <= q.deferrals
             ))
             AND (q.operation != 'group_edit' OR NOT EXISTS (
               SELECT 1 FROM federation_outbox AS earlier
               WHERE earlier.peer = q.peer
                 AND earlier.operation = 'group_edit'
                 AND json_extract(earlier.payload, '$.group.id') = json_extract(q.payload, '$.group.id')
                 AND earlier.seq < q.seq
             ))
           ORDER BY q.deferrals, q.seq LIMIT 1""",  # noqa: S608
        params,
    ).fetchone()
    if row is None:
        return None
    return Work(
        row["seq"],
        Request(row["operation"], json.loads(row["payload"])),
        None if row["message_id"] is None else DeliveryKey(row["message_id"], row["recipient"]),
        row["parent_state"],
        row["submission"],
    )


def claim_work(conn: sqlite3.Connection, work: Work) -> bool:
    if work.delivery is None:
        return (
            conn.execute("SELECT 1 FROM federation_outbox WHERE seq = ?", (work.seq,)).fetchone()
            is not None
        )
    with durable_write(conn):
        claimed = conn.execute(
            """UPDATE federation_deliveries SET dispatch = 'started'
               WHERE (message_id, recipient) = (
                 SELECT message_id, recipient FROM federation_outbox WHERE seq = ?
               ) AND state = 'queued'""",
            (work.seq,),
        )
        return claimed.rowcount == 1


def defer_work(conn: sqlite3.Connection, work: Work) -> None:
    conn.execute(
        "UPDATE federation_outbox SET deferrals = deferrals + 1 WHERE seq = ?", (work.seq,)
    )


def repair_missing_admission(conn: sqlite3.Connection, work: Work) -> None:
    if work.request.operation != GROUP_EVENT or work.delivery is None:
        return
    with durable_write(conn):
        row = conn.execute(
            """SELECT q.peer, q.recipient, g.id, g.home, g.name, g.version, g.remote_open,
                      g.conversation_id, g.metadata_revision,
                      c.name AS current_name, c.description, c.created_by, c.created_at, m.revision
               FROM federation_outbox AS q
               JOIN group_posts AS p USING (message_id)
               JOIN group_instances AS g ON g.id = p.instance_id
               JOIN conversations AS c ON c.id = g.conversation_id
               JOIN group_audience AS a ON a.message_id = q.message_id AND a.handle = q.recipient
               JOIN group_memberships AS m ON m.instance_id = g.id AND m.handle = q.recipient
                 AND m.revision = a.revision
               WHERE q.seq = ? AND m.active AND NOT g.retired
                 AND NOT EXISTS (
                     SELECT 1 FROM federation_outbox AS pending WHERE pending.peer = q.peer
                       AND pending.operation = 'group_membership'
                       AND json_extract(pending.payload, '$.group.id') = +g.id
                       AND json_extract(pending.payload, '$.recipient') = +q.recipient
                       AND json_extract(pending.payload, '$.active') = 1
                       AND json_extract(pending.payload, '$.revision') = +m.revision
                 )""",
            (work.seq,),
        ).fetchone()
        if row is None:
            return
        group = GroupKey(row["home"], row["name"], row["id"], row["version"])
        grant = GroupMembership(
            group,
            row["recipient"],
            row["revision"],
            True,
            bool(row["remote_open"]),
            wire_name(row["created_by"], group.home),
            row["created_at"],
        )
        enqueue_progress(conn, group.home, row["peer"], grant.request())
        revision = int(row["metadata_revision"])
        if revision == 0 and (
            row["description"] is not None or row["conversation_id"] != group.reference(group.home)
        ):
            revision = int(
                conn.execute(
                    "UPDATE group_instances SET metadata_revision = metadata_revision + 1"
                    " WHERE id = ? RETURNING metadata_revision",
                    (group.id,),
                ).fetchone()[0]
            )
        if revision > 0:
            current_name = row["current_name"] or row["conversation_id"].removeprefix("group:")
            metadata = GroupMetadata(group, revision, current_name, row["description"])
            enqueue_metadata(conn, group.home, row["peer"], metadata, lane="progress")


def queued_count(conn: sqlite3.Connection, peer: str) -> int:
    return int(
        conn.execute("SELECT count(*) FROM federation_outbox WHERE peer = ?", (peer,)).fetchone()[0]
    )


def has_queued_work(
    conn: sqlite3.Connection, peer: str, *, skip_operations: Collection[str] = ()
) -> bool:
    if not skip_operations:
        return (
            conn.execute(
                "SELECT 1 FROM federation_outbox WHERE peer = ? LIMIT 1", (peer,)
            ).fetchone()
            is not None
        )
    return (
        conn.execute(
            "SELECT 1 FROM federation_outbox"
            " WHERE peer = ? AND operation NOT IN (SELECT value FROM json_each(?)) LIMIT 1",
            (peer, json.dumps(sorted(skip_operations))),
        ).fetchone()
        is not None
    )


def _mark_received(conn: sqlite3.Connection, delivery: DeliveryKey) -> None:
    conn.execute(
        "UPDATE federation_deliveries SET state = 'received', error = NULL, dispatch = NULL"
        " WHERE message_id = ? AND recipient = ? AND state != 'received'",
        (delivery.message_id, delivery.recipient),
    )


def _settle_canceled_copy(
    conn: sqlite3.Connection, delivery: DeliveryKey, error: str | None
) -> bool:
    settled = conn.execute(
        """UPDATE federation_deliveries SET state = ?, error = ?, dispatch = NULL
           WHERE message_id = ? AND recipient = ? AND dispatch = 'canceled'""",
        ("received" if error is None else "failed", error, delivery.message_id, delivery.recipient),
    )
    if settled.rowcount:
        report_group_delivery(conn, delivery)
    return settled.rowcount == 1


def _settle_canceled_submission(
    conn: sqlite3.Connection, message_id: str, error: str | None
) -> bool:
    settled = conn.execute(
        "UPDATE group_posts SET submission = ?, error = ? WHERE message_id = ? AND error = ?",
        (
            "received" if error is None else "failed",
            error,
            message_id,
            MESSAGE_DELETED_UNCONFIRMED,
        ),
    )
    return settled.rowcount == 1


def settle_work(conn: sqlite3.Connection, work: Work, error: str | None = None) -> bool:
    with durable_write(conn):
        removed = conn.execute("DELETE FROM federation_outbox WHERE seq = ?", (work.seq,))
        if removed.rowcount == 0:
            if work.submission is not None:
                return _settle_canceled_submission(conn, work.submission, error)
            return work.delivery is not None and _settle_canceled_copy(conn, work.delivery, error)
        if work.delivery is not None:
            if error is None:
                _mark_received(conn, work.delivery)
            else:
                conn.execute(
                    "UPDATE federation_deliveries SET state = 'failed', error = ?, dispatch = NULL"
                    " WHERE message_id = ? AND recipient = ? AND state = 'queued'",
                    (error, work.delivery.message_id, work.delivery.recipient),
                )
            if work.request.operation == GROUP_EVENT:
                report_group_delivery(conn, work.delivery)
        if work.submission is not None:
            conn.execute(
                "UPDATE group_posts SET submission = ?, error = ?"
                " WHERE message_id = ? AND submission = 'queued'",
                ("received" if error is None else "failed", error, work.submission),
            )
        return True


def report_group_delivery(
    conn: sqlite3.Connection, delivery: DeliveryKey, *, initial: bool = False
) -> None:
    row = conn.execute(
        """SELECT o.machine AS author_machine, o.wire_id, m.sender,
                  CASE WHEN NOT r.tombstone_read THEN r.read_at END AS read_at,
                  g.id, g.home, g.name, g.version, d.state, d.error
           FROM group_posts AS p
           JOIN group_instances AS g ON g.id = p.instance_id
           JOIN message_origins AS o ON o.message_id = p.message_id
           JOIN messages AS m ON m.id = p.message_id
           JOIN receipts AS r ON r.message_id = m.id
           JOIN meta AS local ON local.key = 'federation_machine' AND local.value = g.home
           LEFT JOIN federation_deliveries AS d USING (message_id, recipient)
           WHERE o.machine != g.home AND p.message_id = ? AND r.recipient = ?""",
        (delivery.message_id, delivery.recipient),
    ).fetchone()
    if row is None:
        return
    group = GroupKey(row["home"], row["name"], row["id"], row["version"])
    report = GroupReport(
        group=group,
        origin=Origin(row["author_machine"], row["wire_id"]),
        author=row["sender"],
        destination=wire_name(delivery.recipient, group.home),
        delivery=Delivery(row["state"] or "received", row["error"]),
        read_at=row["read_at"],
    )
    queue = enqueue_relay if initial else enqueue_progress
    queue(conn, group.home, row["author_machine"], report.request())


def cancel_group_deliveries(conn: sqlite3.Connection, group: GroupKey, recipient: str) -> None:
    conn.execute(
        """DELETE FROM federation_outbox WHERE operation = 'group_membership' AND peer = ?
             AND json_extract(payload, '$.group.id') = ?
             AND json_extract(payload, '$.recipient') = ?""",
        (recipient.partition("/")[0], group.id, recipient),
    )
    canceled = conn.execute(
        """UPDATE federation_deliveries SET state = 'failed',
             error = CASE dispatch WHEN 'started' THEN ? ELSE 'membership_ended' END,
             dispatch = CASE dispatch WHEN 'started' THEN 'canceled' END
           WHERE recipient = ? AND state = 'queued'
            AND message_id IN (SELECT message_id FROM group_posts WHERE instance_id = ?)
           RETURNING message_id""",
        (MEMBERSHIP_ENDED_UNCONFIRMED, recipient, group.id),
    ).fetchall()
    for row in canceled:
        conn.execute(
            "DELETE FROM federation_outbox WHERE message_id = ? AND recipient = ?",
            (row["message_id"], recipient),
        )
        report_group_delivery(conn, DeliveryKey(row["message_id"], recipient))


@dataclass(frozen=True)
class CanceledPayloads:
    count: int
    unidentified: int
    never_sent: frozenset[str]
    peers: frozenset[str]


def _payload_origin(row: sqlite3.Row) -> tuple[object, object] | None:
    try:
        payload = json.loads(row["payload"])
        wire = (payload if row["operation"] == DELIVER_DM else payload["post"])["origin"]
        return wire["machine"], wire["id"]
    except (ValueError, TypeError, KeyError):
        return None


def _message_payloads(conn: sqlite3.Connection, message_id: str) -> tuple[list[sqlite3.Row], int]:
    origin = message_origin(conn, message_id)
    selected: list[sqlite3.Row] = []
    unidentified = 0
    for row in conn.execute(
        "SELECT seq, peer, operation, payload, message_id, recipient, submission"
        " FROM federation_outbox WHERE operation IN (?, ?, ?)",
        (DELIVER_DM, GROUP_SUBMIT, GROUP_EVENT),
    ):
        owner = row["message_id"] or row["submission"]
        if owner is not None:
            if owner == message_id:
                selected.append(row)
            continue
        found = _payload_origin(row)
        if found is None or (
            origin is None
            and conn.execute(
                "SELECT 1 FROM message_origins WHERE machine = ? AND wire_id = ?",
                (str(found[0]), str(found[1])),
            ).fetchone()
            is None
        ):
            unidentified += 1
        elif origin is not None and found == (origin.machine, origin.id):
            selected.append(row)
    return selected, unidentified


def cancel_message_work(conn: sqlite3.Connection, message_id: str) -> CanceledPayloads:
    selected, unidentified = _message_payloads(conn, message_id)
    conn.executemany(
        "DELETE FROM federation_outbox WHERE seq = ?", [(row["seq"],) for row in selected]
    )
    canceled = conn.execute(
        """UPDATE federation_deliveries SET state = 'failed',
             error = CASE dispatch WHEN 'started' THEN ? ELSE ? END,
             dispatch = CASE dispatch WHEN 'started' THEN 'canceled' END
           WHERE message_id = ? AND state = 'queued' RETURNING recipient, dispatch""",
        (MESSAGE_DELETED_UNCONFIRMED, MESSAGE_DELETED, message_id),
    ).fetchall()
    conn.execute(
        "UPDATE group_posts SET submission = 'failed', error = ?"
        " WHERE message_id = ? AND submission = 'queued'",
        (MESSAGE_DELETED_UNCONFIRMED, message_id),
    )
    for row in canceled:
        report_group_delivery(conn, DeliveryKey(message_id, row["recipient"]))
    return CanceledPayloads(
        len(selected),
        unidentified,
        frozenset(row["recipient"] for row in canceled if row["dispatch"] is None),
        frozenset(row["peer"] for row in selected),
    )


def record_late_copy(conn: sqlite3.Connection, message_id: str, reader: str, *, read: bool) -> None:
    if "/" not in reader:
        return
    found = (
        ("known", "peer_read_late", "skipped", "no_local_agent")
        if read
        else ("uncertain", "peer_copy", None, None)
    )
    conn.execute(
        """INSERT INTO deletion_recipients
             (message_id, recipient, evidence, detail, notice, notice_detail)
           SELECT message_id, ?, ?, ?, ?, ? FROM message_deletions WHERE message_id = ?
           ON CONFLICT (message_id, recipient) DO UPDATE SET evidence = excluded.evidence,
             detail = excluded.detail, notice = excluded.notice,
             notice_detail = excluded.notice_detail
           WHERE evidence IN ('uncertain', 'none')""",
        (reader, *found, message_id),
    )


def record_remote_read(conn: sqlite3.Connection, ack: ReadAck, peer: str, message_id: str) -> bool:
    receipt = conn.execute(
        """SELECT r.read_at FROM receipts AS r
           JOIN federation_deliveries AS d USING (message_id, recipient)
           JOIN messages AS m ON m.id = r.message_id
           JOIN conversations AS c ON c.id = m.conversation_id
           WHERE r.message_id = ? AND r.recipient = ? AND d.peer = ? AND c.kind = 'dm'""",
        (message_id, ack.reader, peer),
    ).fetchone()
    if receipt is None:
        return False
    if receipt["read_at"] is not None:
        return bool(receipt["read_at"] == ack.read_at)
    conn.execute(
        "UPDATE receipts SET read_at = ? WHERE message_id = ? AND recipient = ?",
        (ack.read_at, message_id, ack.reader),
    )
    record_late_copy(conn, message_id, ack.reader, read=True)
    _mark_received(conn, DeliveryKey(message_id, ack.reader))
    conn.execute(
        "DELETE FROM federation_outbox WHERE message_id = ? AND recipient = ?",
        (message_id, ack.reader),
    )
    return True


def record_group_read(conn: sqlite3.Connection, ack: GroupRead, peer: str, message_id: str) -> bool:
    receipt = conn.execute(
        """SELECT r.read_at FROM receipts AS r
           JOIN federation_deliveries AS d USING (message_id, recipient)
           JOIN group_posts AS p ON p.message_id = r.message_id
           WHERE r.message_id = ? AND r.recipient = ? AND d.peer = ? AND p.instance_id = ?
             AND (d.state != 'failed' OR d.dispatch = 'canceled')""",
        (message_id, ack.reader, peer, ack.group.id),
    ).fetchone()
    if receipt is None:
        return False
    if receipt["read_at"] is not None:
        return bool(receipt["read_at"] == ack.read_at)
    conn.execute(
        "UPDATE receipts SET read_at = ? WHERE message_id = ? AND recipient = ?",
        (ack.read_at, message_id, ack.reader),
    )
    record_late_copy(conn, message_id, ack.reader, read=True)
    delivery = DeliveryKey(message_id, ack.reader)
    _mark_received(conn, delivery)
    conn.execute(
        "DELETE FROM federation_outbox WHERE message_id = ? AND recipient = ?",
        (message_id, ack.reader),
    )
    report_group_delivery(conn, delivery)
    return True
