from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

ADMIN_BODY_LIMIT = 65_536
ADMIN_STATUS_LIMIT = 200
SCREENING_WARNING = "warning: message flagged by screening"
SCREENING_SUBJECT_WARNING = "warning: mail subject flagged by screening"

type ParticipantKind = Literal["agent", "human"]
type ConversationKind = Literal["dm", "group", "mail", "topic"]
type MemberRole = Literal["member", "from", "to", "cc", "subscriber"]
type Ping = Literal["none", "hold", "idle", "now"]
type Notification = Literal["none", "idle", "now"]
type PingState = Literal["pending", "sending", "sent", "confirmed", "read", "failed"]
type DeliveryState = Literal["queued", "received", "failed"]


class Emit(Protocol):
    def __call__(self, event: str, /, **fields: object) -> None: ...


def quiet(event: str, /, **fields: object) -> None:
    return None


@dataclass(frozen=True)
class Runtime:
    env: Mapping[str, str] = field(repr=False)
    clock: Callable[[], str]
    token: Callable[[], str]
    stdin: Callable[[], str]
    deadline: float = 20.0
    trace: Emit = quiet


@dataclass(frozen=True)
class Participant:
    handle: str
    kind: ParticipantKind
    route: str | None
    created_at: str
    pruned_at: str | None = None


@dataclass(frozen=True)
class RosterEntry:
    handle: str
    kind: ParticipantKind


@dataclass(frozen=True)
class JoinOutcome:
    current: Participant
    previous: Participant | None
    displaced: tuple[str, ...]


@dataclass(frozen=True)
class BellhopSession:
    session_id: str
    agent: str | None


@dataclass(frozen=True)
class LiveSession(BellhopSession):
    harness: str
    title: str | None
    cwd: str | None
    reachable: bool
    reachability_checked: bool


@dataclass(frozen=True)
class Invitation:
    id: str
    sender: str
    session_id: str
    body: str
    created_at: str
    recipient: str | None = None
    ping_state: PingState = "pending"
    bellhop_id: str | None = None
    read_at: str | None = None
    effective_ping: str | None = None


@dataclass(frozen=True)
class Conversation:
    id: str
    kind: ConversationKind
    name: str | None
    subject: str | None
    project: str | None
    created_by: str
    created_at: str
    subject_flagged: bool = False
    archived: bool = False


@dataclass(frozen=True)
class ListedGroup:
    conversation: Conversation
    open: bool
    joined: bool


@dataclass(frozen=True)
class NewGroup:
    name: str
    project: str | None
    joinable: bool
    remote_open: bool = False


@dataclass(frozen=True)
class Delivery:
    state: DeliveryState
    error: str | None


@dataclass(frozen=True)
class Message:
    id: str
    conversation_id: str
    sender: str
    body: str
    parent_id: str | None
    created_at: str
    flagged: bool = False
    group_position: int | None = None
    submission: Delivery | None = None


@dataclass(frozen=True)
class AuditOutcome:
    action: Literal["flag", "reject", "error"]
    model: str | None = None
    score: float | None = None
    category: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class AuditEvent:
    attempt_id: str
    conversation_id: str
    sender: str
    recipients: tuple[str, ...]
    created_at: str
    outcome: AuditOutcome


@dataclass(frozen=True)
class Receipt:
    message_id: str
    recipient: str
    ping: Ping
    ping_state: PingState | None
    bellhop_id: str | None
    inline: bool
    read_at: str | None
    delivery: Delivery | None = None


@dataclass(frozen=True)
class InboxEntry:
    conversation: Conversation
    unread: int
    mentions: int
    sender: str
    flagged_unread: int = 0


@dataclass(frozen=True)
class Attachment:
    id: str
    sha256: str
    filename: str
    media_type: str
    size: int


@dataclass(frozen=True)
class DestinationDelivery:
    recipient: str
    delivery: Delivery


@dataclass(frozen=True)
class MessageStatus:
    revision: int | None = None
    deliveries: tuple[DestinationDelivery, ...] = ()
    deliveries_truncated: bool = False


@dataclass(frozen=True)
class Sequenced:
    seq: int
    message: Message
    status: MessageStatus = MessageStatus()


@dataclass(frozen=True)
class SearchQuery:
    text: str
    conversation_id: str | None
    sender: str | None
    since: str | None
    before: str | None
    has_attachment: bool
    include_archived: bool
    limit: int


@dataclass(frozen=True)
class SearchHit:
    message: Sequenced
    conversation: Conversation


@dataclass(frozen=True)
class ConversationSummary:
    conversation: Conversation
    members: tuple[str, ...]
    messages: int
    first_seq: int | None
    last: Sequenced | None


@dataclass(frozen=True)
class Snapshot:
    cursor: int
    conversations: tuple[ConversationSummary, ...]
    status_cursor: int | None = None


@dataclass(frozen=True)
class Page:
    summary: ConversationSummary | None
    messages: tuple[Sequenced, ...]
    files: Mapping[str, Sequence[Attachment]]
    more: bool


@dataclass(frozen=True)
class Batch:
    cursor: int
    messages: tuple[Sequenced, ...]
    files: Mapping[str, Sequence[Attachment]]
    touched: tuple[ConversationSummary, ...]
    full: bool
    scanned: int


@dataclass(frozen=True)
class MessageUpdate:
    id: str
    conversation_id: str
    seq: int
    parent_id: str | None
    group_position: int | None
    submission: Delivery | None
    status: MessageStatus


@dataclass(frozen=True)
class StatusBatch:
    revision: int
    updates: tuple[MessageUpdate, ...]
    full: bool = False


@dataclass(frozen=True)
class BellhopMessage:
    id: str
    state: PingState
    urgency: str | None
    detail: str | None
