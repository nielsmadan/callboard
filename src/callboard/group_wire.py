from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, Self

from callboard.federation_wire import (
    WIRE_ID,
    Origin,
    decode_origin,
    fingerprint,
    invalid,
    qualified_by,
    timestamp,
)
from callboard.models import DESCRIPTION_LIMIT, Delivery, Notification, ParticipantKind
from callboard.refs import NAME, split_qualified_name
from callboard.transport import Request

GROUP_LOOKUP = "group_lookup"
GROUP_CHANGE = "group_change"
GROUP_EDIT = "group_edit"
GROUP_METADATA = "group_metadata"
GROUP_MEMBERSHIP = "group_membership"
GROUP_SUBMIT = "group_submit"
GROUP_EVENT = "group_event"
GROUP_READ = "group_read"
GROUP_REPORT = "group_report"
MEMBERSHIP_ENDED_UNCONFIRMED = "membership_ended_unconfirmed"
MESSAGE_DELETED = "message_deleted"
MESSAGE_DELETED_UNCONFIRMED = "message_deleted_unconfirmed"
PARENT_DELIVERY_FAILED = "parent_delivery_failed"
UNCONFIRMED_ERRORS = (MEMBERSHIP_ENDED_UNCONFIRMED, MESSAGE_DELETED_UNCONFIRMED)
GROUP_OPERATIONS = frozenset(
    {
        GROUP_LOOKUP,
        GROUP_CHANGE,
        GROUP_EDIT,
        GROUP_METADATA,
        GROUP_MEMBERSHIP,
        GROUP_SUBMIT,
        GROUP_EVENT,
        GROUP_READ,
        GROUP_REPORT,
    }
)
MAX_POSITION = 2**63 - 1

type Change = Literal["add", "remove", "join"]
type EditAction = Literal["rename", "describe"]


@dataclass(frozen=True)
class GroupKey:
    home: str
    name: str
    id: str
    version: int

    def reference(self, machine: str) -> str:
        return f"group:{local_name(f'{self.home}/{self.name}', machine)}"

    def payload(self) -> dict[str, object]:
        return {"home": self.home, "name": self.name, "id": self.id, "version": self.version}


@dataclass(frozen=True)
class GroupChange:
    group: GroupKey
    origin: Origin
    actor: str
    kind: ParticipantKind
    action: Change
    target: str
    admission: int | None

    def request(self) -> Request:
        return Request(
            GROUP_CHANGE,
            {
                "group": self.group.payload(),
                "origin": self.origin.payload(),
                "actor": self.actor,
                "kind": self.kind,
                "action": self.action,
                "target": self.target,
                "admission": self.admission,
            },
        )


@dataclass(frozen=True)
class GroupMembership:
    group: GroupKey
    recipient: str
    revision: int
    active: bool
    remote_open: bool
    creator: str
    created_at: str

    def request(self) -> Request:
        return Request(
            GROUP_MEMBERSHIP,
            {
                "group": self.group.payload(),
                "recipient": self.recipient,
                "revision": self.revision,
                "active": self.active,
                "remote_open": self.remote_open,
                "creator": self.creator,
                "created_at": self.created_at,
            },
        )


@dataclass(frozen=True)
class GroupPost:
    origin: Origin
    sender: str
    kind: ParticipantKind
    body: str
    parent: Origin | None
    created_at: str
    ping: Notification

    def payload(self) -> dict[str, object]:
        return {
            "origin": self.origin.payload(),
            "sender": self.sender,
            "kind": self.kind,
            "body": self.body,
            "parent": None if self.parent is None else self.parent.payload(),
            "created_at": self.created_at,
            "ping": self.ping,
        }

    def fingerprint(self, group: GroupKey, *, with_parent: bool) -> str:
        post = self if with_parent else replace(self, parent=None)
        return fingerprint(Request(GROUP_EVENT, {"group": group.payload(), "post": post.payload()}))


@dataclass(frozen=True)
class GroupSubmission:
    group: GroupKey
    post: GroupPost
    admission: int

    def request(self) -> Request:
        return Request(
            GROUP_SUBMIT,
            {
                "group": self.group.payload(),
                "post": self.post.payload(),
                "admission": self.admission,
            },
        )


@dataclass(frozen=True)
class GroupEvent:
    group: GroupKey
    post: GroupPost
    recipient: str
    admission: int
    position: int
    mentioned: bool

    def request(self) -> Request:
        return Request(
            GROUP_EVENT,
            {
                "group": self.group.payload(),
                "post": self.post.payload(),
                "recipient": self.recipient,
                "admission": self.admission,
                "position": self.position,
                "mentioned": self.mentioned,
            },
        )


@dataclass(frozen=True)
class GroupRead:
    group: GroupKey
    origin: Origin
    reader: str
    read_at: str

    def request(self) -> Request:
        return Request(
            GROUP_READ,
            {
                "group": self.group.payload(),
                "origin": self.origin.payload(),
                "reader": self.reader,
                "read_at": self.read_at,
            },
        )


@dataclass(frozen=True, kw_only=True)
class GroupReport:
    group: GroupKey
    origin: Origin
    author: str
    destination: str
    delivery: Delivery
    read_at: str | None

    def request(self) -> Request:
        return Request(
            GROUP_REPORT,
            {
                "group": self.group.payload(),
                "origin": self.origin.payload(),
                "reader": self.destination,
                "recipient": self.author,
                "state": self.delivery.state,
                "error": self.delivery.error,
                "read_at": self.read_at,
            },
        )


@dataclass(frozen=True)
class GroupEdit:
    group: GroupKey
    origin: Origin
    actor: str
    action: EditAction
    name: str | None
    description: str | None
    admission: int

    def __post_init__(self) -> None:
        if self.action == "rename":
            if self.name is None or self.description is not None:
                raise ValueError("rename edit requires name and no description")
        elif self.action == "describe":
            if self.name is not None:
                raise ValueError("describe edit cannot carry a name")
        else:
            raise ValueError(f"unsupported group edit action: {self.action!r}")

    @classmethod
    def rename(cls, group: GroupKey, origin: Origin, actor: str, name: str, admission: int) -> Self:
        return cls(group, origin, actor, "rename", name, None, admission)

    @classmethod
    def describe(
        cls,
        group: GroupKey,
        origin: Origin,
        actor: str,
        description: str | None,
        admission: int,
    ) -> Self:
        return cls(group, origin, actor, "describe", None, description, admission)

    def request(self) -> Request:
        return Request(
            GROUP_EDIT,
            {
                "group": self.group.payload(),
                "origin": self.origin.payload(),
                "actor": self.actor,
                "action": self.action,
                "name": self.name,
                "description": self.description,
                "admission": self.admission,
            },
        )


@dataclass(frozen=True)
class GroupMetadata:
    group: GroupKey
    revision: int
    name: str
    description: str | None

    def request(self) -> Request:
        return Request(
            GROUP_METADATA,
            {
                "group": self.group.payload(),
                "revision": self.revision,
                "name": self.name,
                "description": self.description,
            },
        )


type GroupExchange = (
    GroupMembership
    | GroupChange
    | GroupEdit
    | GroupMetadata
    | GroupSubmission
    | GroupEvent
    | GroupRead
    | GroupReport
)


def local_name(qualified: str, machine: str) -> str:
    return qualified.removeprefix(f"{machine}/")


def wire_name(handle: str, machine: str) -> str:
    return handle if "/" in handle else f"{machine}/{handle}"


def wire_group(value: object, home: str) -> GroupKey:
    if not isinstance(value, dict) or value.keys() != {"home", "name", "id", "version"}:
        raise invalid()
    name, identity = value["name"], value["id"]
    if value["home"] != home or not isinstance(identity, str) or not WIRE_ID.fullmatch(identity):
        raise invalid()
    return GroupKey(home, group_name(name), identity, position(value["version"]))


def group_name(value: object) -> str:
    if not isinstance(value, str) or NAME.fullmatch(value) is None:
        raise invalid()
    return value


def position(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= MAX_POSITION:
        raise invalid()
    return value


def _qualified(value: object) -> str:
    if not isinstance(value, str) or split_qualified_name(value) is None:
        raise invalid()
    return value


def _kind(value: object) -> ParticipantKind:
    if value not in ("agent", "human"):
        raise invalid()
    return value


def _boolean(value: object) -> bool:
    if not isinstance(value, bool):
        raise invalid()
    return value


def _description(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise invalid()
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise invalid() from error
    if len(value) > DESCRIPTION_LIMIT:
        raise invalid()
    return value.strip() or None


def _post(value: object) -> GroupPost:
    if not isinstance(value, dict) or value.keys() != {
        "origin",
        "sender",
        "kind",
        "body",
        "parent",
        "created_at",
        "ping",
    }:
        raise invalid()
    origin = decode_origin(value["origin"])
    parent = None if value["parent"] is None else decode_origin(value["parent"])
    body, ping = value["body"], value["ping"]
    if parent == origin or not isinstance(body, str) or not body.strip():
        raise invalid()
    if ping not in ("none", "idle", "now"):
        raise invalid()
    try:
        body.encode("utf-8")
    except UnicodeEncodeError as error:
        raise invalid() from error
    return GroupPost(
        origin,
        qualified_by(value["sender"], origin.machine),
        _kind(value["kind"]),
        body,
        parent,
        timestamp(value["created_at"]),
        ping,
    )


def _change(payload: Mapping[str, object], peer: str, machine: str) -> GroupChange:
    if payload.keys() != {"group", "origin", "actor", "kind", "action", "target", "admission"}:
        raise invalid()
    group = wire_group(payload["group"], machine)
    origin = decode_origin(payload["origin"])
    actor, target = qualified_by(payload["actor"], peer), _qualified(payload["target"])
    action = payload["action"]
    if origin.machine != peer or action not in ("add", "remove", "join"):
        raise invalid()
    admission = payload["admission"]
    if action == "join" and (actor != target or admission is not None):
        raise invalid()
    return GroupChange(
        group,
        origin,
        actor,
        _kind(payload["kind"]),
        action,
        target,
        None if action == "join" else position(admission),
    )


def _membership(payload: Mapping[str, object], peer: str, machine: str) -> GroupMembership:
    if payload.keys() != {
        "group",
        "recipient",
        "revision",
        "active",
        "remote_open",
        "creator",
        "created_at",
    }:
        raise invalid()
    return GroupMembership(
        wire_group(payload["group"], peer),
        qualified_by(payload["recipient"], machine),
        position(payload["revision"]),
        _boolean(payload["active"]),
        _boolean(payload["remote_open"]),
        qualified_by(payload["creator"], peer),
        timestamp(payload["created_at"]),
    )


def _submission(payload: Mapping[str, object], peer: str, machine: str) -> GroupSubmission:
    if payload.keys() != {"group", "post", "admission"}:
        raise invalid()
    post = _post(payload["post"])
    if post.origin.machine != peer:
        raise invalid()
    return GroupSubmission(
        wire_group(payload["group"], machine), post, position(payload["admission"])
    )


def _event(payload: Mapping[str, object], peer: str, machine: str) -> GroupEvent:
    if payload.keys() != {"group", "post", "recipient", "admission", "position", "mentioned"}:
        raise invalid()
    event = GroupEvent(
        wire_group(payload["group"], peer),
        _post(payload["post"]),
        qualified_by(payload["recipient"], machine),
        position(payload["admission"]),
        position(payload["position"]),
        _boolean(payload["mentioned"]),
    )
    if event.position <= event.admission:
        raise invalid()
    return event


def _read(payload: Mapping[str, object], peer: str, machine: str) -> GroupRead:
    if payload.keys() != {"group", "origin", "reader", "read_at"}:
        raise invalid()
    return GroupRead(
        wire_group(payload["group"], machine),
        decode_origin(payload["origin"]),
        qualified_by(payload["reader"], peer),
        timestamp(payload["read_at"]),
    )


def _report(payload: Mapping[str, object], peer: str, machine: str) -> GroupReport:
    if payload.keys() != {"group", "origin", "reader", "recipient", "state", "error", "read_at"}:
        raise invalid()
    origin = decode_origin(payload["origin"])
    state, error, read_at = payload["state"], payload["error"], payload["read_at"]
    if origin.machine != machine:
        raise invalid()
    if state == "failed":
        if not isinstance(error, str) or NAME.fullmatch(error) is None:
            raise invalid()
    elif state not in ("queued", "received") or error is not None:
        raise invalid()
    if read_at is not None and state != "received":
        raise invalid()
    return GroupReport(
        group=wire_group(payload["group"], peer),
        origin=origin,
        author=qualified_by(payload["recipient"], machine),
        destination=_qualified(payload["reader"]),
        delivery=Delivery(state, error),
        read_at=None if read_at is None else timestamp(read_at),
    )


def _edit(payload: Mapping[str, object], peer: str, machine: str) -> GroupEdit:
    if payload.keys() != {"group", "origin", "actor", "action", "name", "description", "admission"}:
        raise invalid()
    group = wire_group(payload["group"], machine)
    origin = decode_origin(payload["origin"])
    actor = qualified_by(payload["actor"], peer)
    action = payload["action"]
    if origin.machine != peer:
        raise invalid()
    admission = position(payload["admission"])
    if action == "rename":
        if payload["description"] is not None:
            raise invalid()
        return GroupEdit.rename(group, origin, actor, group_name(payload["name"]), admission)
    if action == "describe":
        if payload["name"] is not None:
            raise invalid()
        return GroupEdit.describe(
            group, origin, actor, _description(payload["description"]), admission
        )
    raise invalid()


def _metadata(payload: Mapping[str, object], peer: str, _machine: str) -> GroupMetadata:
    if payload.keys() != {"group", "revision", "name", "description"}:
        raise invalid()
    return GroupMetadata(
        wire_group(payload["group"], peer),
        position(payload["revision"]),
        group_name(payload["name"]),
        _description(payload["description"]),
    )


def decode_group(request: Request, peer: str, machine: str) -> GroupExchange | str:
    if request.operation == GROUP_LOOKUP:
        if request.payload.keys() != {"name"}:
            raise invalid()
        return group_name(request.payload["name"])
    decoders: Mapping[str, Callable[[Mapping[str, object], str, str], GroupExchange]] = {
        GROUP_CHANGE: _change,
        GROUP_EDIT: _edit,
        GROUP_METADATA: _metadata,
        GROUP_MEMBERSHIP: _membership,
        GROUP_SUBMIT: _submission,
        GROUP_EVENT: _event,
        GROUP_READ: _read,
        GROUP_REPORT: _report,
    }
    return decoders[request.operation](request.payload, peer, machine)


def group_accepted(request: Request) -> dict[str, object]:
    return {"operation": request.operation, "fingerprint": fingerprint(request)}


def without_parent(request: Request) -> Request:
    post = request.payload["post"]
    if not isinstance(post, dict):
        raise invalid()
    return Request(request.operation, {**request.payload, "post": {**post, "parent": None}})
