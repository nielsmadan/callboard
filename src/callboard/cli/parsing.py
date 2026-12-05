import argparse
import re
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any, NoReturn

from callboard.errors import CallboardError


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **{**kwargs, "allow_abbrev": False})

    def error(self, message: str) -> NoReturn:
        raise CallboardError(message, code="usage")


AS_HELP = "act as this handle"
SECURITY_CONSENT = (
    "send message subjects, bodies and attachment filenames to the screening provider"
)
SEARCH_DASH_HINT = "; a QUERY that starts with '-' goes after --, as in: callboard search -- -x"
DASH_HINT = "; a TEXT that starts with '-' goes after --, as in: callboard dm nanna -- -x"


def _as_flag() -> "_Parser":
    parent = _Parser(add_help=False)
    parent.add_argument(
        "--as", dest="as_handle", metavar="HANDLE", default=argparse.SUPPRESS, help=AS_HELP
    )
    return parent


def _rejected_as() -> "_Parser":
    parent = _Parser(add_help=False)
    parent.add_argument(
        "--as",
        dest="as_handle",
        metavar="HANDLE",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    return parent


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="callboard", description="Chat, mail and pings between coding agents.")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    parser.add_argument("--as", dest="as_handle", metavar="HANDLE", help=AS_HELP)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", parser_class=_Parser)
    join = commands.add_parser("join", help="join callboard as a handle from this session")
    join.add_argument("handle")
    join.add_argument("--human", action="store_true", help="join as a human, with no route")
    join.add_argument("--json", action="store_true", help="print one JSON object")
    who = commands.add_parser("who", parents=[_as_flag()], help="list participants")
    who.add_argument("--json", action="store_true", help="print one JSON object")
    prune = commands.add_parser(
        "prune", parents=[_rejected_as()], help="deactivate inactive agent handles"
    )
    prune.add_argument("--dry-run", action="store_true", help="list eligible handles")
    prune.add_argument("--json", action="store_true", help="print one JSON object")
    _add_session_commands(commands)
    doctor = commands.add_parser(
        "doctor", parents=[_as_flag()], help="check the store, data directory and bellhop"
    )
    doctor.add_argument("--json", action="store_true", help="print one JSON object")
    doctor.add_argument(
        "--reping", action="store_true", help="ring receipts that bellhop never accepted"
    )
    doctor.add_argument(
        "--prune", action="store_true", help="remove unreferenced attachments; truncate the WAL"
    )
    log = commands.add_parser("log", help="show what callboard did lately, from its trace file")
    log.add_argument(
        "words",
        nargs="*",
        metavar="TEXT",
        help="show only events that contain every TEXT, such as a message id or a handle",
    )
    log.add_argument(
        "-n", "--lines", type=_positive, default=40, metavar="N", help="how many events"
    )
    log.add_argument(
        "--errors", action="store_true", help="show only what failed or rang with a warning"
    )
    log.add_argument("--json", action="store_true", help="print one JSON object")
    for name, verb in (
        ("archive", "hide a conversation from default listings"),
        ("restore", "bring an archived conversation back"),
    ):
        change = commands.add_parser(name, help=verb)
        change.add_argument(
            "--as",
            dest="as_handle",
            metavar="HUMAN",
            default=argparse.SUPPRESS,
            help="required: the registered human handle that acts; CALLBOARD_AS is ignored",
        )
        change.add_argument("conversation_id", metavar="CONVERSATION_ID")
        change.add_argument("--json", action="store_true", help="print one JSON object")
    _add_chat(commands)
    _add_reading(commands)
    _add_admin(commands)
    _add_security(commands)
    _add_federation(commands)
    return parser


def _session_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session", metavar="ID", help="match an exact live session id")
    parser.add_argument("--title", help="match an exact session title")
    parser.add_argument("--cwd", metavar="PATH", help="match a session working directory")


def _add_session_commands(commands: "argparse._SubParsersAction[_Parser]") -> None:
    sessions = commands.add_parser("sessions", help="list live sessions and their handles")
    _session_filters(sessions)
    output = sessions.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print one JSON object")
    output.add_argument(
        "--field", choices=("session_id", "cwd", "handle"), help="print one field from one match"
    )
    invite = commands.add_parser("invite", parents=[_as_flag()], help="invite a live session")
    _session_filters(invite)
    invite.add_argument(
        "text", nargs="?", metavar="TEXT", help="invitation text; stdin when omitted"
    )
    invite.add_argument("--json", action="store_true", help="print one JSON object")


MAX_LIMIT = 1_000_000
MAX_ADMIN_LIMIT = 500
MAX_SEARCH_LIMIT = 500
MAX_SEQ = 2**63 - 1
MIN_INTERVAL = 0.05
MAX_INTERVAL = 10.0


def _within(high: int) -> Callable[[str], int]:
    def check(text: str) -> int:
        value = int(text) if text.isascii() and text.isdigit() else 0
        if not 1 <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from 1 to {high}, got '{text}'")
        return value

    return check


def _interval(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not MIN_INTERVAL <= value <= MAX_INTERVAL:
        raise argparse.ArgumentTypeError(
            f"must be a number of seconds from {MIN_INTERVAL} to {MAX_INTERVAL:g}, got '{text}'"
        )
    return value


_positive = _within(MAX_LIMIT)

DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _day(text: str) -> str:
    try:
        if DAY.fullmatch(text) and date.fromisoformat(text):
            return text
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"must be a UTC date as YYYY-MM-DD, got '{text}'")


def _handles(text: str) -> list[str]:
    return [handle.strip() for handle in text.split(",") if handle.strip()]


def _add_chat(commands: "argparse._SubParsersAction[_Parser]") -> None:
    dm = commands.add_parser("dm", parents=[_as_flag()], help="send a direct message")
    dm.add_argument("to", metavar="HANDLE", help="local handle or peer/handle")
    dm.add_argument("text", nargs="?", metavar="TEXT", help="message text; stdin when omitted")
    ringing = dm.add_mutually_exclusive_group()
    ringing.add_argument("--now", action="store_true", help="ring as an interrupt")
    ringing.add_argument("--no-ping", action="store_true", help="store without ringing")
    dm.add_argument("--reply-to", metavar="MESSAGE", help="reply to a message in this chat")
    dm.add_argument(
        "--attach", action="append", default=[], metavar="PATH", help="attach a file; repeatable"
    )
    dm.add_argument("--json", action="store_true", help="print one JSON object")
    group = commands.add_parser(
        "group", parents=[_as_flag()], help="create, change and post to groups"
    )
    actions = group.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    create = actions.add_parser("create", parents=[_as_flag()], help="create a group")
    create.add_argument("name")
    create.add_argument("--members", type=_handles, action="extend", default=[], metavar="A,B,C")
    create.add_argument("--open", action="store_true", help="let any participant join")
    create.add_argument(
        "--remote-open", action="store_true", help="let participants on paired machines join"
    )
    create.add_argument("--project", metavar="P")
    create.add_argument("--json", action="store_true", help="print one JSON object")
    join = actions.add_parser("join", parents=[_as_flag()], help="join an open group")
    join.add_argument("name")
    join.add_argument("--json", action="store_true", help="print one JSON object")
    listing = actions.add_parser(
        "list", parents=[_as_flag()], help="list open groups and the groups you are in"
    )
    listing.add_argument("--project", metavar="P", help="only groups of this project")
    listing.add_argument("--include-archived", action="store_true", help="list archived groups too")
    listing.add_argument("--json", action="store_true", help="print one JSON object")
    for action, verb in (("add", "add a member"), ("remove", "remove a member")):
        change = actions.add_parser(action, parents=[_as_flag()], help=verb)
        change.add_argument("name")
        change.add_argument("handle")
        change.add_argument("--json", action="store_true", help="print one JSON object")
    send = actions.add_parser(
        "send", parents=[_as_flag()], help="post to a group; @handle rings a member"
    )
    send.add_argument("name")
    send.add_argument("text", nargs="?", metavar="TEXT", help="message text; stdin when omitted")
    send.add_argument("--now", action="store_true", help="ring mentioned members as an interrupt")
    send.add_argument("--reply-to", metavar="MESSAGE", help="reply to a message in this group")
    send.add_argument(
        "--attach", action="append", default=[], metavar="PATH", help="attach a file; repeatable"
    )
    send.add_argument("--json", action="store_true", help="print one JSON object")
    _add_mail(commands)


def _add_mail(commands: "argparse._SubParsersAction[_Parser]") -> None:
    mail = commands.add_parser("mail", parents=[_as_flag()], help="send and reply to mail")
    actions = mail.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    send = actions.add_parser("send", parents=[_as_flag()], help="start a mail thread")
    send.add_argument("--to", type=_handles, action="extend", required=True, metavar="A,B")
    send.add_argument("--cc", type=_handles, action="extend", default=[], metavar="C,D")
    send.add_argument("--subject", required=True, metavar="S")
    send.add_argument("text", nargs="?", metavar="TEXT", help="message text; stdin when omitted")
    send.add_argument("--urgent", action="store_true", help="ring recipients instead of holding")
    send.add_argument(
        "--attach", action="append", default=[], metavar="PATH", help="attach a file; repeatable"
    )
    send.add_argument("--json", action="store_true", help="print one JSON object")
    reply = actions.add_parser(
        "reply", parents=[_as_flag()], help="reply to other active thread members"
    )
    reply.add_argument("message_id", metavar="MESSAGE")
    reply.add_argument("text", nargs="?", metavar="TEXT", help="message text; stdin when omitted")
    reply.add_argument("--urgent", action="store_true", help="ring recipients instead of holding")
    reply.add_argument(
        "--attach", action="append", default=[], metavar="PATH", help="attach a file; repeatable"
    )
    reply.add_argument("--json", action="store_true", help="print one JSON object")


def _add_reading(commands: "argparse._SubParsersAction[_Parser]") -> None:
    inbox = commands.add_parser(
        "inbox", parents=[_as_flag()], help="unread counts per conversation"
    )
    inbox.add_argument("--json", action="store_true", help="print one JSON object")
    listing = commands.add_parser(
        "conversations", parents=[_as_flag()], help="list your chats and mail threads"
    )
    listing.add_argument(
        "--include-archived", action="store_true", help="list archived conversations too"
    )
    listing.add_argument("--json", action="store_true", help="print one JSON object")
    read = commands.add_parser(
        "read", parents=[_as_flag()], help="print unread messages and mark them read"
    )
    read.add_argument("ref", help="@handle, group:<name>, mail:<id>, a message or an invitation id")
    read.add_argument("--peek", action="store_true", help="do not mark anything read")
    read.add_argument("--json", action="store_true", help="print one JSON object")
    history = commands.add_parser(
        "history", parents=[_as_flag()], help="print the latest messages of a conversation"
    )
    history.add_argument("ref", help="@handle, group:<name>, mail:<id> or a message id")
    history.add_argument("--limit", type=_positive, default=20, metavar="N")
    history.add_argument("--json", action="store_true", help="print one JSON object")
    _add_search(commands)
    receipts = commands.add_parser(
        "receipts", parents=[_as_flag()], help="ping and read state per recipient"
    )
    receipts.add_argument("message_id", metavar="MESSAGE", help="message or invitation id")
    receipts.add_argument("--json", action="store_true", help="print one JSON object")
    attachment = commands.add_parser("attachment", parents=[_as_flag()], help="fetch attachments")
    files = attachment.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    files.required = True
    get = files.add_parser("get", parents=[_as_flag()], help="print the stored path or copy it")
    get.add_argument("attachment_id", metavar="ATTACHMENT")
    get.add_argument("--out", metavar="PATH", help="copy the file here instead")
    get.add_argument("--json", action="store_true", help="print one JSON object")


def _add_search(commands: "argparse._SubParsersAction[_Parser]") -> None:
    search = commands.add_parser(
        "search", parents=[_as_flag()], help="find messages in your conversations by text"
    )
    search.add_argument("query", metavar="QUERY", help="text to find, ignoring case")
    search.add_argument(
        "--in",
        dest="scope",
        metavar="REF",
        help="only this conversation: @handle, group:<name> or mail:<id>",
    )
    search.add_argument("--from", dest="sender", metavar="HANDLE", help="only messages from HANDLE")
    search.add_argument(
        "--since", type=_day, metavar="YYYY-MM-DD", help="only messages from this UTC day on"
    )
    search.add_argument(
        "--before", type=_day, metavar="YYYY-MM-DD", help="only messages before this UTC day"
    )
    search.add_argument(
        "--has-attachment", action="store_true", help="only messages with attachments"
    )
    search.add_argument(
        "--include-archived", action="store_true", help="search archived conversations too"
    )
    search.add_argument(
        "--limit",
        type=_within(MAX_SEARCH_LIMIT),
        default=50,
        metavar="N",
        help=f"how many matches, at most {MAX_SEARCH_LIMIT}",
    )
    search.add_argument("--json", action="store_true", help="print one JSON object")


def _add_admin(commands: "argparse._SubParsersAction[_Parser]") -> None:
    admin = commands.add_parser(
        "admin",
        parents=[_rejected_as()],
        description="Read every conversation in the store. Nothing is marked read.",
    )
    actions = admin.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    audit = actions.add_parser(
        "audit", parents=[_rejected_as()], help="list recent message screening events"
    )
    audit.add_argument(
        "--limit",
        type=_within(MAX_ADMIN_LIMIT),
        default=50,
        metavar="N",
        help=f"how many events, at most {MAX_ADMIN_LIMIT}",
    )
    audit.add_argument("--json", action="store_true", help="print one JSON object")
    conversations = actions.add_parser(
        "conversations",
        parents=[_rejected_as()],
        help="list active conversations with their latest message",
    )
    conversations.add_argument(
        "--include-archived", action="store_true", help="list archived conversations too"
    )
    conversations.add_argument("--json", action="store_true", help="print one JSON object")
    history = actions.add_parser(
        "history", parents=[_rejected_as()], help="print a page of any conversation's messages"
    )
    history.add_argument("conversation_id", metavar="CONVERSATION_ID")
    history.add_argument(
        "--before", type=_within(MAX_SEQ), metavar="SEQ", help="only messages before this seq"
    )
    history.add_argument(
        "--limit",
        type=_within(MAX_ADMIN_LIMIT),
        default=50,
        metavar="N",
        help=f"how many messages, at most {MAX_ADMIN_LIMIT}",
    )
    history.add_argument("--json", action="store_true", help="print one JSON object")
    history.add_argument(
        "--messages-only", action="store_true", help="omit the conversation summary"
    )
    statuses = actions.add_parser(
        "message-status", parents=[_rejected_as()], help="show current status for selected messages"
    )
    statuses.add_argument("conversation_id", metavar="CONVERSATION_ID")
    statuses.add_argument("message_ids", nargs="+", metavar="MESSAGE_ID")
    statuses.add_argument(
        "--json", action="store_true", required=True, help="print one JSON object"
    )
    watch = actions.add_parser(
        "watch", parents=[_rejected_as()], help="stream new messages as they arrive"
    )
    watch.add_argument(
        "--interval",
        type=_interval,
        default=0.25,
        metavar="SECONDS",
        help=f"how often to look for changes, {MIN_INTERVAL} to {MAX_INTERVAL:g} seconds",
    )
    watch.add_argument("--json", action="store_true", help="print one JSON object per line")


def _add_security(commands: "argparse._SubParsersAction[_Parser]") -> None:
    security = commands.add_parser(
        "security", parents=[_rejected_as()], help="configure message screening"
    )
    actions = security.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    setup = actions.add_parser(
        "setup", parents=[_rejected_as()], help="choose a provider and enable message screening"
    )
    setup.add_argument("--mode", choices=("llm", "decisions"), required=True)
    setup.add_argument("--model", required=True, metavar="ID", help="specific screening model ID")
    setup.add_argument("--consent", action="store_true", help=f"agree to {SECURITY_CONSENT}")
    setup.add_argument(
        "--helper", metavar="EXECUTABLE", help="screening helper path or command name"
    )
    setup.add_argument("--timeout", type=float, metavar="SECONDS", help="scoring deadline")
    setup.add_argument(
        "--flag-threshold", type=float, metavar="SCORE", help="minimum score to flag"
    )
    setup.add_argument(
        "--reject-threshold", type=float, metavar="SCORE", help="minimum score to reject"
    )
    setup.add_argument("--json", action="store_true", help="print one JSON object")


def _add_federation(commands: "argparse._SubParsersAction[_Parser]") -> None:
    federation = commands.add_parser("federation", help="exchange messages with paired peers")
    actions = federation.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    sync_help = "process pending remote notifications, refresh directories, and drain outgoing work"
    sync = actions.add_parser("sync", help=sync_help, description=sync_help)
    sync.add_argument("peer", nargs="?", metavar="PEER")
    sync.add_argument("--json", action="store_true", help="print one JSON object")
    receive = actions.add_parser(
        "receive", help="receive one exchange through an SSH forced command"
    )
    receive.add_argument("peer", metavar="PEER")
    worker = actions.add_parser("worker", help="deliver and notify continuously for one store")
    service = actions.add_parser("service", help="print a per-user worker service definition")
    service.add_argument("manager", choices=("launchd", "systemd"))
    service.add_argument(
        "--bin-dir",
        type=Path,
        action="append",
        default=[],
        metavar="ABSOLUTE_PATH",
        help="add a trusted directory for Bellhop's helper programs; repeatable",
    )
    authorize = actions.add_parser("authorized-key", help="print a restricted SSH authorized key")
    authorize.add_argument("peer", metavar="PEER")
    authorize.add_argument("--public-key", required=True, type=Path, metavar="FILE")
    for command in (receive, worker):
        command.add_argument("--config", required=True, type=Path, metavar="ABSOLUTE_PATH")
        command.add_argument("--store", required=True, type=Path, metavar="ABSOLUTE_PATH")
    for command in (worker, service):
        command.add_argument("--bellhop", required=True, type=Path, metavar="ABSOLUTE_PATH")
    for command in (service, authorize):
        command.add_argument("--program", required=True, type=Path, metavar="ABSOLUTE_PATH")
    worker.add_argument("--syslog", action="store_true", help=argparse.SUPPRESS)


def _utf8(argument: str) -> bool:
    try:
        argument.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


SEARCH_FLAGS = frozenset(
    {"--", "--as", "--json", "--in", "--from", "--since", "--before"}
    | {"--has-attachment", "--include-archived", "--limit"}
)
TEXT_COMMANDS = (("dm",), ("invite",), ("group", "send"), ("mail", "send"), ("mail", "reply"))
PRIVATE_COMMANDS = (*TEXT_COMMANDS, ("search",))


def _words(argv: Sequence[str]) -> list[str]:
    words: list[str] = []
    skip = False
    for argument in argv:
        if skip:
            skip = False
        elif argument == "--as":
            skip = True
        elif not argument.startswith("-"):
            words.append(argument)
    return words


def _dash_query(argv: Sequence[str], message: str) -> bool:
    missing = message == "the following arguments are required: QUERY"
    return (
        missing
        and private_operation(argv) == ("search",)
        and any(
            argument.startswith("-") and argument.split("=", 1)[0] not in SEARCH_FLAGS
            for argument in argv
        )
    )


def _dash_text(argv: Sequence[str], message: str) -> bool:
    unknown = message.removeprefix("unrecognized arguments: ")
    single = unknown != message and unknown.startswith("-") and not unknown.startswith("--")
    return single and text_operation(argv) is not None


def _operation(argv: Sequence[str], commands: Sequence[tuple[str, ...]]) -> tuple[str, ...] | None:
    words = _words(argv)
    return next((command for command in commands if tuple(words[: len(command)]) == command), None)


def text_operation(argv: Sequence[str]) -> tuple[str, ...] | None:
    return _operation(argv, TEXT_COMMANDS)


def private_operation(argv: Sequence[str]) -> tuple[str, ...] | None:
    return _operation(argv, PRIVATE_COMMANDS)


def parse(argv: Sequence[str]) -> argparse.Namespace:
    if not all(_utf8(argument) for argument in argv):
        raise CallboardError("an argument is not valid UTF-8 text", code="usage")
    try:
        return build_parser().parse_args(argv)
    except CallboardError as error:
        if error.code == "usage" and _dash_query(argv, str(error)):
            raise CallboardError(f"{error}{SEARCH_DASH_HINT}", code="usage") from error
        if error.code != "usage" or not _dash_text(argv, str(error)):
            raise
        raise CallboardError(f"{error}{DASH_HINT}", code="usage") from error


def json_requested(argv: Sequence[str]) -> bool:
    return "--json" in argv
