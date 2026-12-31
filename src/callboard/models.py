from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal, Protocol

ADMIN_BODY_LIMIT = 65_536
ADMIN_STATUS_LIMIT = 200
AWAY_NOTE_LIMIT = 1_000
DESCRIPTION_LIMIT = 1_000
MAX_AWAY = timedelta(days=365)
STAMP = "%Y-%m-%dT%H:%M:%SZ"
MAX_SEQ = 2**63 - 1
SCREENING_WARNING = "warning: message flagged by screening"
SCREENING_SUBJECT_WARNING = "warning: mail subject flagged by screening"

type ParticipantKind = Literal["agent", "human"]
type ConversationKind = Literal["dm", "group", "mail", "topic"]
type MemberRole = Literal["member", "from", "to", "cc", "subscriber"]
type Ping = Literal["none", "hold", "idle", "now"]
type Notification = Literal["none", "idle", "now"]
type PingState = Literal["pending", "sending", "sent", "confirmed", "read", "failed"]
type DeliveryState = Literal["queued", "received", "failed"]
type Attention = Literal["all", "mentions", "mute"]

WAITING_STATES: frozenset[PingState] = frozenset({"pending", "sending"})

DEFAULT_ATTENTION: Mapping[ConversationKind, Attention] = {
    "dm": "all",
    "group": "mentions",
    "mail": "all",
    "topic": "all",
}


def attention_level(kind: ConversationKind, level: Attention | None) -> Attention:
    return level or DEFAULT_ATTENTION[kind]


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


def rebinds(previous: Participant | None, kind: ParticipantKind, route: str | None) -> bool:
    return previous is not None and (previous.kind, previous.route) != (kind, route)


@dataclass(frozen=True)
class RosterEntry:
    handle: str
    kind: ParticipantKind


@dataclass(frozen=True)
class JoinOutcome:
    current: Participant
    previous: Participant | None
    displaced: tuple[str, ...]
    ended_away: bool = False
    still_away: bool = False

    @property
    def rebound(self) -> bool:
        return rebinds(self.previous, self.current.kind, self.current.route)


@dataclass(frozen=True)
class Away:
    handle: str
    note: str | None
    ends_at: str | None
    started_at: str


@dataclass(frozen=True)
class BellhopSession:
    session_id: str
    agent: str | None
    reported_harness: str | None = field(default=None, kw_only=True, compare=False)


@dataclass(frozen=True)
class ConfiguredAgent:
    handle: str
    session_id: str | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class LiveSession(BellhopSession):
    harness: str
    title: str | None
    cwd: str | None
    reachable: bool
    reachability_checked: bool


@dataclass(frozen=True)
class RunningRoutes:
    routes: frozenset[str] = frozenset()
    exact_opencode: frozenset[str] = frozenset()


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
    description: str | None = None


@dataclass(frozen=True)
class ListedGroup:
    conversation: Conversation
    open: bool
    joined: bool


@dataclass(frozen=True)
class GroupOpenness:
    local: bool | None
    remote: bool | None


@dataclass(frozen=True)
class NewGroup:
    name: str
    project: str | None
    joinable: bool
    remote_open: bool = False
    description: str | None = None


@dataclass(frozen=True)
class Delivery:
    state: DeliveryState
    error: str | None


@dataclass(frozen=True)
class GroupInfo:
    conversation: Conversation
    open: bool
    joined: bool
    members: tuple[str, ...] | None
    aliases: tuple[str, ...]
    messages: int
    attention: Attention | None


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
    thread_id: str | None = None
    deleted: bool = False
    sender_route: str | None = None


@dataclass(frozen=True)
class ThreadRef:
    root: str
    subject: str | None
    subject_flagged: bool = False
    root_deleted: bool = False


@dataclass(frozen=True)
class ThreadSummary:
    count: int
    latest_at: str
    latest_sender: str


@dataclass(frozen=True)
class WaitingRing:
    message_id: str
    recipient: str
    bellhop_id: str


def waiting_rings(
    rows: Iterable[tuple[str, str, str | None, str | None]],
) -> list[WaitingRing]:
    return [
        WaitingRing(message_id, recipient, bellhop_id)
        for message_id, recipient, bellhop_id, state in rows
        if bellhop_id is not None and state in WAITING_STATES
    ]


@dataclass(frozen=True)
class ThreadView:
    conversation: Conversation
    root: str
    messages: Sequence[Message]
    following: bool | None
    waiting_rings: Sequence[WaitingRing]


@dataclass(frozen=True)
class Delivered:
    message: Message
    tagged: tuple[str, ...] = ()
    notify_away: tuple[Away, ...] = ()
    via_mail: bool = False


@dataclass(frozen=True)
class Ringing:
    now: bool
    silenced: bool


@dataclass(frozen=True)
class AuditOutcome:
    action: Literal["flag", "reject", "error"]
    model: str | None = None
    score: float | None = None
    category: str | None = None
    error_code: str | None = None


type Evidence = Literal["known", "uncertain", "none", "author"]
type Authority = Literal["sender", "local_operator"]
type NoticeState = Literal["pending", "stored", "refused", "skipped", "uncertain"]


@dataclass(frozen=True, kw_only=True)
class Deletion:
    message_id: str
    conversation_id: str
    sender: str
    deleted_by: str | None
    authority: Authority
    observed_handle: str | None
    deleted_at: str
    reason: str
    queued_canceled: int
    queued_unidentified: int
    peer_locations: tuple[str, ...]
    peer_locations_complete: bool


@dataclass(frozen=True)
class WaitingReply:
    message_id: str
    sender: str
    recipient: str
    state: Literal["expected_to_fail", "failed"]


@dataclass(frozen=True)
class DeletionRecipient:
    recipient: str
    evidence: Evidence
    detail: str
    bellhop_copy: str | None
    notice: NoticeState | None
    notice_detail: str | None
    notice_bellhop_id: str | None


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
    thread: ThreadRef | None = None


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
class MessageFilter:
    since: str | None = None
    before_day: str | None = None
    before_seq: int | None = None
    after_seq: int | None = None
    sender: str | None = None
    mentions: str | None = None
    replies_to: str | None = None

    @property
    def ascending(self) -> bool:
        return self.after_seq is not None


@dataclass(frozen=True)
class SearchQuery:
    text: str | None
    filters: MessageFilter
    conversation_id: str | None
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
    aliases: tuple[str, ...] = ()
    openness: GroupOpenness | None = None


@dataclass(frozen=True)
class Snapshot:
    cursor: int
    conversations: tuple[ConversationSummary, ...]
    status_cursor: int | None = None
    other_conversations: bool | None = None


@dataclass(frozen=True)
class Page:
    conversation_id: str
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
    tombstone: str | None = None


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
