import re
from dataclasses import dataclass
from uuid import UUID

from callboard.errors import CallboardError

MESSAGE_ID = re.compile(r"cb_[0-9a-f]{12}")
INVITATION_ID = re.compile(r"ci_[0-9a-f]{12}")
OPENCODE_SESSION_ID = re.compile(r"ses[A-Za-z0-9_-]+", re.ASCII)
NAME_LIMIT = 64
NAME = re.compile(rf"[a-z0-9][a-z0-9_-]{{0,{NAME_LIMIT - 1}}}")
TARGET = rf"{NAME.pattern}(?:/{NAME.pattern})?"
CONVERSATION_ID = re.compile(rf"group:{TARGET}|mail:{NAME.pattern}|dm:{TARGET}:{TARGET}")


@dataclass(frozen=True)
class ConversationRef:
    conversation_id: str


@dataclass(frozen=True)
class MessageRef:
    message_id: str


type Ref = ConversationRef | MessageRef


def split_qualified_name(text: str) -> tuple[str, str] | None:
    machine, slash, name = text.partition("/")
    if slash and NAME.fullmatch(machine) and NAME.fullmatch(name):
        return machine, name
    return None


def is_target_name(text: str) -> bool:
    return NAME.fullmatch(text) is not None or split_qualified_name(text) is not None


def is_uuid_session_id(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def is_opencode_session_id(value: str) -> bool:
    return OPENCODE_SESSION_ID.fullmatch(value) is not None


def validate_handle(handle: str, source: str = "handle") -> str:
    if NAME.fullmatch(handle) is None:
        raise CallboardError(
            f"{source} '{handle}' is not a valid handle; use up to {NAME_LIMIT} lowercase"
            " letters, digits, '_' and '-', starting with a letter or digit",
            code="usage",
        )
    return handle


def validate_target(handle: str, source: str = "handle") -> str:
    if is_target_name(handle):
        return handle
    if "/" not in handle:
        return validate_handle(handle, source)
    raise CallboardError(
        f"{source} '{handle}' is not a valid target; use handle or machine/handle", code="usage"
    )


def dm_id(one: str, other: str) -> str:
    first, second = sorted((one, other))
    return f"dm:{first}:{second}"


def parse_conversation_id(text: str) -> str:
    if CONVERSATION_ID.fullmatch(text) is None:
        raise CallboardError(
            f"unknown conversation id '{text}'; use group:<name>, dm:<a>:<b> or mail:<id>"
            " as callboard admin conversations --include-archived lists them",
            code="usage",
        )
    return text


def ref_of(conversation_id: str, caller: str) -> str:
    handles = conversation_id.split(":")[1:]
    if not conversation_id.startswith("dm:") or caller not in handles:
        return conversation_id
    others = [handle for handle in handles if handle != caller]
    return f"@{others[0] if others else caller}"


def parse_ref(text: str, caller: str) -> Ref:
    if text.startswith("@") and is_target_name(text[1:]):
        return ConversationRef(dm_id(caller, text[1:]))
    kind, _, value = text.partition(":")
    if (kind == "group" and is_target_name(value)) or (kind == "mail" and NAME.fullmatch(value)):
        return ConversationRef(text)
    if MESSAGE_ID.fullmatch(text):
        return MessageRef(text)
    raise CallboardError(
        f"unknown ref '{text}'; use @handle, group:<name>, mail:<id> or a message id cb_…",
        code="usage",
    )
