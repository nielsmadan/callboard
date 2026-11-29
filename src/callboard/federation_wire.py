import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from callboard.models import Notification, ParticipantKind
from callboard.refs import NAME, split_qualified_name
from callboard.transport import ExchangeError, Request

DELIVER_DM = "deliver_dm"
READ_ACK = "read_ack"
WIRE_ID = re.compile(r"[0-9a-f]{32}")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


@dataclass(frozen=True)
class Origin:
    machine: str
    id: str

    def payload(self) -> dict[str, object]:
        return {"machine": self.machine, "id": self.id}


@dataclass(frozen=True)
class Direct:
    origin: Origin
    sender: str
    recipient: str
    sender_kind: ParticipantKind
    body: str
    parent: Origin | None
    created_at: str
    ping: Notification

    def request(self) -> Request:
        return Request(
            DELIVER_DM,
            {
                "origin": self.origin.payload(),
                "sender": self.sender,
                "recipient": self.recipient,
                "sender_kind": self.sender_kind,
                "body": self.body,
                "parent": None if self.parent is None else self.parent.payload(),
                "created_at": self.created_at,
                "ping": self.ping,
            },
        )


@dataclass(frozen=True)
class ReadAck:
    origin: Origin
    reader: str
    read_at: str

    def request(self) -> Request:
        return Request(
            READ_ACK,
            {"origin": self.origin.payload(), "reader": self.reader, "read_at": self.read_at},
        )


def invalid() -> ExchangeError:
    return ExchangeError("rejected", "invalid message or receipt", code="invalid_request")


def decode_origin(value: object) -> Origin:
    if not isinstance(value, dict) or value.keys() != {"machine", "id"}:
        raise invalid()
    machine, wire_id = value["machine"], value["id"]
    if (
        not isinstance(machine, str)
        or NAME.fullmatch(machine) is None
        or not isinstance(wire_id, str)
        or WIRE_ID.fullmatch(wire_id) is None
    ):
        raise invalid()
    return Origin(machine, wire_id)


def timestamp(value: object) -> str:
    if not isinstance(value, str) or TIMESTAMP.fullmatch(value) is None:
        raise invalid()
    try:
        datetime.fromisoformat(value)
    except ValueError as error:
        raise invalid() from error
    return value


def qualified_by(value: object, machine: str) -> str:
    name = split_qualified_name(value) if isinstance(value, str) else None
    if not isinstance(value, str) or name is None or name[0] != machine:
        raise invalid()
    return value


def decode_direct(payload: Mapping[str, object], peer: str, machine: str) -> Direct:
    if payload.keys() != {
        "origin",
        "sender",
        "recipient",
        "sender_kind",
        "body",
        "parent",
        "created_at",
        "ping",
    }:
        raise invalid()
    origin = decode_origin(payload["origin"])
    parent = decode_origin(payload["parent"]) if payload["parent"] is not None else None
    kind, body, ping = payload["sender_kind"], payload["body"], payload["ping"]
    if (
        origin.machine != peer
        or (parent is not None and (parent == origin or parent.machine not in (peer, machine)))
        or kind not in ("agent", "human")
        or not isinstance(body, str)
        or not body.strip()
        or ping not in ("none", "idle", "now")
    ):
        raise invalid()
    try:
        body.encode("utf-8")
    except UnicodeEncodeError as error:
        raise invalid() from error
    return Direct(
        origin,
        qualified_by(payload["sender"], peer),
        qualified_by(payload["recipient"], machine),
        kind,
        body,
        parent,
        timestamp(payload["created_at"]),
        ping,
    )


def decode_read_ack(payload: Mapping[str, object], peer: str, machine: str) -> ReadAck:
    if payload.keys() != {"origin", "reader", "read_at"}:
        raise invalid()
    origin = decode_origin(payload["origin"])
    if origin.machine != machine:
        raise invalid()
    return ReadAck(origin, qualified_by(payload["reader"], peer), timestamp(payload["read_at"]))


def accepted(request: Request) -> dict[str, object]:
    recipient_key = "reader" if request.operation == READ_ACK else "recipient"
    return {
        "operation": request.operation,
        "origin": request.payload["origin"],
        "recipient": request.payload[recipient_key],
    }


def fingerprint(request: Request) -> str:
    canonical = json.dumps(
        [request.operation, request.payload], sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()
