from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

type Code = Literal[
    "attachment_missing",
    "attachment_not_found",
    "bellhop_failed",
    "conversation_not_found",
    "doctor_failed",
    "federation_failed",
    "group_closed",
    "group_exists",
    "group_limit",
    "handle_taken",
    "hls_unavailable",
    "identity_ambiguous",
    "identity_not_found",
    "internal_error",
    "interrupted",
    "invalid_config",
    "invalid_environment",
    "message_deleted",
    "message_not_found",
    "message_redacted",
    "no_active_recipients",
    "not_a_member",
    "not_in_session",
    "outbox_capacity",
    "schema_too_new",
    "screening_input_too_large",
    "screening_rejected",
    "screening_unavailable",
    "session_ambiguous",
    "session_field_missing",
    "session_not_found",
    "store_unavailable",
    "unknown_handle",
    "usage",
]

ATTACHMENT_NOT_FOUND: Code = "attachment_not_found"
ATTACHMENT_MISSING: Code = "attachment_missing"
INVALID_CONFIG: Code = "invalid_config"
BELLHOP_FAILED: Code = "bellhop_failed"
DOCTOR_FAILED: Code = "doctor_failed"
FEDERATION_FAILED: Code = "federation_failed"
HLS_UNAVAILABLE: Code = "hls_unavailable"
IDENTITY_AMBIGUOUS: Code = "identity_ambiguous"
IDENTITY_NOT_FOUND: Code = "identity_not_found"
CONVERSATION_NOT_FOUND: Code = "conversation_not_found"
GROUP_CLOSED: Code = "group_closed"
GROUP_EXISTS: Code = "group_exists"
GROUP_LIMIT: Code = "group_limit"
HANDLE_TAKEN: Code = "handle_taken"
MESSAGE_DELETED: Code = "message_deleted"
MESSAGE_NOT_FOUND: Code = "message_not_found"
MESSAGE_REDACTED: Code = "message_redacted"
NO_ACTIVE_RECIPIENTS: Code = "no_active_recipients"
NOT_A_MEMBER: Code = "not_a_member"
INTERNAL_ERROR: Code = "internal_error"
INTERRUPTED: Code = "interrupted"
INVALID_ENVIRONMENT: Code = "invalid_environment"
NOT_IN_SESSION: Code = "not_in_session"
OUTBOX_CAPACITY: Code = "outbox_capacity"
SCHEMA_TOO_NEW: Code = "schema_too_new"
SCREENING_INPUT_TOO_LARGE: Code = "screening_input_too_large"
SCREENING_REJECTED: Code = "screening_rejected"
SCREENING_UNAVAILABLE: Code = "screening_unavailable"
SESSION_AMBIGUOUS: Code = "session_ambiguous"
SESSION_FIELD_MISSING: Code = "session_field_missing"
SESSION_NOT_FOUND: Code = "session_not_found"
STORE_UNAVAILABLE: Code = "store_unavailable"
UNKNOWN_HANDLE: Code = "unknown_handle"
USAGE: Code = "usage"

FAILURE_EXIT = 1
USAGE_EXIT = 2
NOT_FOUND_EXIT = 3
HLS_UNAVAILABLE_EXIT = 5
INTERRUPTED_EXIT = 130

EXIT_CODES: Mapping[Code, int] = MappingProxyType(
    {
        ATTACHMENT_NOT_FOUND: NOT_FOUND_EXIT,
        ATTACHMENT_MISSING: FAILURE_EXIT,
        INVALID_CONFIG: USAGE_EXIT,
        BELLHOP_FAILED: FAILURE_EXIT,
        DOCTOR_FAILED: FAILURE_EXIT,
        FEDERATION_FAILED: FAILURE_EXIT,
        HLS_UNAVAILABLE: HLS_UNAVAILABLE_EXIT,
        IDENTITY_AMBIGUOUS: NOT_FOUND_EXIT,
        IDENTITY_NOT_FOUND: NOT_FOUND_EXIT,
        CONVERSATION_NOT_FOUND: NOT_FOUND_EXIT,
        GROUP_CLOSED: FAILURE_EXIT,
        GROUP_EXISTS: FAILURE_EXIT,
        GROUP_LIMIT: FAILURE_EXIT,
        HANDLE_TAKEN: FAILURE_EXIT,
        MESSAGE_DELETED: FAILURE_EXIT,
        MESSAGE_NOT_FOUND: NOT_FOUND_EXIT,
        MESSAGE_REDACTED: FAILURE_EXIT,
        NO_ACTIVE_RECIPIENTS: FAILURE_EXIT,
        NOT_A_MEMBER: NOT_FOUND_EXIT,
        INTERNAL_ERROR: FAILURE_EXIT,
        INTERRUPTED: INTERRUPTED_EXIT,
        INVALID_ENVIRONMENT: FAILURE_EXIT,
        NOT_IN_SESSION: NOT_FOUND_EXIT,
        OUTBOX_CAPACITY: FAILURE_EXIT,
        SCHEMA_TOO_NEW: FAILURE_EXIT,
        SCREENING_INPUT_TOO_LARGE: FAILURE_EXIT,
        SCREENING_REJECTED: FAILURE_EXIT,
        SCREENING_UNAVAILABLE: FAILURE_EXIT,
        SESSION_AMBIGUOUS: NOT_FOUND_EXIT,
        SESSION_FIELD_MISSING: NOT_FOUND_EXIT,
        SESSION_NOT_FOUND: NOT_FOUND_EXIT,
        STORE_UNAVAILABLE: FAILURE_EXIT,
        UNKNOWN_HANDLE: NOT_FOUND_EXIT,
        USAGE: USAGE_EXIT,
    }
)


def exit_code_for(code: Code) -> int:
    return EXIT_CODES[code]
