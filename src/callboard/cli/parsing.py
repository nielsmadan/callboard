import argparse
import re
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise, takewhile
from pathlib import Path
from typing import Any, NoReturn

from callboard.errors import CallboardError
from callboard.models import MAX_AWAY, MAX_SEQ
from callboard.refs import MESSAGE_ID


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **{**kwargs, "allow_abbrev": False})

    def error(self, message: str) -> NoReturn:
        raise CallboardError(message, code="usage")


AS_HELP = "act as this handle"
AS_REFUSED = {
    "join": "join does not take --as; it joins the session it runs in",
    "federation": "federation does not take --as",
}
ATTENTION_LEVELS = ("all", "mentions", "mute")
SECURITY_CONSENT = (
    "send message subjects, bodies, attachment filenames, group descriptions, away notes"
    " and deletion reasons to the screening provider"
)
DESCRIBE_DASH_HINT = (
    "; a TEXT that starts with '-' goes after --, as in: callboard group describe ops -- -x"
)
DESCRIPTION_DASH_HINT = "; a TEXT that starts with '-' is written --description=-x"
SEARCH_DASH_HINT = "; a QUERY that starts with '-' goes after --, as in: callboard search -- -x"
DASH_HINT = "; a TEXT that starts with '-' goes after --, as in: callboard dm nanna -- -x"
AWAY_DASH_HINT = "; a NOTE that starts with '-' goes after --, as in: callboard away -- -x"


def _as_flag() -> "_Parser":
    parent = _Parser(add_help=False)
    parent.add_argument(
        "--as", dest="as_handle", metavar="HANDLE", default=argparse.SUPPRESS, help=AS_HELP
    )
    return parent


def _rejected_as(dest: str = "as_handle") -> "_Parser":
    parent = _Parser(add_help=False)
    parent.add_argument(
        "--as",
        dest=dest,
        metavar="HANDLE",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    return parent


def _refused_as() -> "_Parser":
    return _rejected_as("refused_as")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="callboard", description="Chat, mail and pings between coding agents.")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    parser.add_argument("--as", dest="as_handle", metavar="HANDLE", help=AS_HELP)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", parser_class=_Parser)
    join = commands.add_parser(
        "join", parents=[_refused_as()], help="join callboard as a handle from this session"
    )
    join.add_argument("handle")
    join_mode = join.add_mutually_exclusive_group()
    join_mode.add_argument("--human", action="store_true", help="join as a human, with no route")
    join_mode.add_argument("--replace-route", metavar="ROUTE", help="replace this exact route")
    join_mode.add_argument("--native-session", metavar="ID", help="claim this native session")
    join.add_argument("--json", action="store_true", help="print one JSON object")
    autojoin = commands.add_parser(
        "autojoin",
        parents=[_rejected_as()],
        help="join callboard at session start for a harness hook",
    )
    autojoin.add_argument(
        "--harness",
        choices=("plain", "claude", "codex", "cursor", "antigravity"),
        default="plain",
        help="hook input and output format (default: plain)",
    )
    autojoin.add_argument(
        "--cwd",
        metavar="PATH",
        help="working directory (defaults to hook stdin cwd or process cwd)",
    )
    autojoin.add_argument(
        "--no-group", action="store_true", help="skip joining or creating a project group"
    )
    autojoin.add_argument(
        "--no-back",
        action="store_true",
        help="do not end away status for an already-joined session",
    )
    autojoin.add_argument(
        "--wait",
        type=_autojoin_wait,
        metavar="SECONDS",
        help="seconds to wait for bellhop session discovery (0 to 30)",
    )
    autojoin.add_argument(
        "--timeout",
        type=_autojoin_timeout,
        metavar="SECONDS",
        help="end-to-end startup deadline in seconds (0.5 to 30)",
    )
    autojoin.add_argument("--json", action="store_true", help="print one JSON object")
    who = commands.add_parser("who", parents=[_as_flag()], help="list participants")
    who.add_argument("--json", action="store_true", help="print one JSON object")
    away = commands.add_parser(
        "away", parents=[_as_flag()], help="hold your rings and tell senders you are away"
    )
    away.add_argument("note", nargs="?", metavar="NOTE", help="what senders are told")
    until = away.add_mutually_exclusive_group()
    until.add_argument(
        "--for", dest="duration", type=_duration, metavar="DURATION", help="such as 30m, 2h or 1d"
    )
    until.add_argument(
        "--until",
        type=_moment,
        metavar="TIME",
        help="an ISO 8601 time with a timezone, such as 2026-12-07T16:00Z",
    )
    away.add_argument("--json", action="store_true", help="print one JSON object")
    back = commands.add_parser(
        "back", parents=[_as_flag()], help="end away and show what is waiting"
    )
    back.add_argument("--json", action="store_true", help="print one JSON object")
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
    doctor.add_argument("--reclaim-handle", metavar="HANDLE", help="inspect reclaim enrollment")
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
        "text", nargs="?", metavar="TEXT", help="invitation text; stdin when omitted or -"
    )
    invite.add_argument("--json", action="store_true", help="print one JSON object")


MAX_LIMIT = 1_000_000
MAX_ADMIN_LIMIT = 500
MAX_SEARCH_LIMIT = 500
MIN_INTERVAL = 0.05
MAX_INTERVAL = 10.0
MAX_AUTOJOIN_WAIT = 30.0
MIN_AUTOJOIN_TIMEOUT = 0.5
MAX_AUTOJOIN_TIMEOUT = 30.0


def _within(high: int) -> Callable[[str], int]:
    def check(text: str) -> int:
        value = int(text) if text.isascii() and text.isdigit() else 0
        if not 1 <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from 1 to {high}, got '{text}'")
        return value

    return check


def _seconds_in_range(text: str, low: float, high: float) -> float:
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not low <= value <= high:
        raise argparse.ArgumentTypeError(
            f"must be a number of seconds from {low:g} to {high:g}, got '{text}'"
        )
    return value


def _interval(text: str) -> float:
    return _seconds_in_range(text, MIN_INTERVAL, MAX_INTERVAL)


def _autojoin_wait(text: str) -> float:
    return _seconds_in_range(text, 0.0, MAX_AUTOJOIN_WAIT)


def _autojoin_timeout(text: str) -> float:
    return _seconds_in_range(text, MIN_AUTOJOIN_TIMEOUT, MAX_AUTOJOIN_TIMEOUT)


_positive = _within(MAX_LIMIT)

DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _day(text: str) -> str:
    try:
        if DAY.fullmatch(text) and date.fromisoformat(text):
            return text
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"must be a UTC date as YYYY-MM-DD, got '{text}'")


DURATION = re.compile(r"([1-9][0-9]{0,5})([mhd])")
DURATION_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def _duration(text: str) -> timedelta:
    match = DURATION.fullmatch(text)
    span = timedelta(**{DURATION_UNITS[match.group(2)]: int(match.group(1))}) if match else None
    if span is None or span > MAX_AWAY:
        raise argparse.ArgumentTypeError(
            f"must be minutes, hours or days up to a year, such as 30m, 2h or 1d, got '{text}'"
        )
    return span


def _moment(text: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(text)
        moment = parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        moment = None
    if moment is None:
        raise argparse.ArgumentTypeError(
            f"must be an ISO 8601 time with a timezone, such as 2026-12-07T16:00Z, got '{text}'"
        )
    return moment


def _day_or_message(text: str) -> str:
    return _message_id(text) if text.startswith("cb_") else _day(text)


def _message_id(text: str) -> str:
    if MESSAGE_ID.fullmatch(text):
        return text
    raise argparse.ArgumentTypeError(f"must be a message id as cb_…, got '{text}'")


def _add_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--since", type=_day, metavar="YYYY-MM-DD", help="only messages from this UTC day on"
    )
    parser.add_argument(
        "--before",
        type=_day_or_message,
        metavar="DAY|MESSAGE",
        help="only messages before this UTC day or message",
    )
    parser.add_argument(
        "--after", type=_message_id, metavar="MESSAGE", help="only messages after this message"
    )
    parser.add_argument("--from", dest="sender", metavar="HANDLE", help="only messages from HANDLE")
    parser.add_argument(
        "--mentions", metavar="HANDLE", help="only group messages that mention HANDLE"
    )
    parser.add_argument(
        "--replies-to", metavar="HANDLE", help="only replies to messages from HANDLE"
    )


def _handles(text: str) -> list[str]:
    return [handle.strip() for handle in text.split(",") if handle.strip()]


def _add_chat(commands: "argparse._SubParsersAction[_Parser]") -> None:
    dm = commands.add_parser("dm", parents=[_as_flag()], help="send a direct message")
    dm.add_argument("to", metavar="HANDLE", help="local handle or peer/handle")
    dm.add_argument("text", nargs="?", metavar="TEXT", help="message text; stdin when omitted or -")
    ringing = dm.add_mutually_exclusive_group()
    ringing.add_argument("--now", action="store_true", help="ring as an interrupt")
    ringing.add_argument("--no-ping", action="store_true", help="store without ringing")
    _add_threading(dm, "chat")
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
    create.add_argument("--description", metavar="TEXT", help="what the group is for")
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
    add = actions.add_parser("add", parents=[_as_flag()], help="add a member")
    add.add_argument("name")
    add.add_argument("handle")
    add.add_argument("--json", action="store_true", help="print one JSON object")
    remove = actions.add_parser(
        "remove", parents=[_as_flag()], help="remove a member, or delete the group with --force"
    )
    remove.add_argument("name", metavar="NAME", help="the group")
    remove.add_argument("handle", nargs="?", metavar="HANDLE", help="the member to remove")
    remove.add_argument(
        "--force",
        action="store_true",
        help="delete the group and its messages; needs --as HUMAN",
    )
    remove.add_argument("--json", action="store_true", help="print one JSON object")
    _add_group_lifecycle(actions)
    send = actions.add_parser(
        "send", parents=[_as_flag()], help="post to a group; @handle rings a member"
    )
    send.add_argument("name")
    send.add_argument(
        "text", nargs="?", metavar="TEXT", help="message text; stdin when omitted or -"
    )
    send.add_argument("--now", action="store_true", help="ring mentioned members as an interrupt")
    _add_threading(send, "group")
    send.add_argument(
        "--attach", action="append", default=[], metavar="PATH", help="attach a file; repeatable"
    )
    send.add_argument("--json", action="store_true", help="print one JSON object")
    _add_mail(commands)
    delete = commands.add_parser(
        "delete",
        parents=[_rejected_as()],
        help="delete one message you sent; reason from stdin or --no-reason",
        description="Delete one message this session's handle sent from this machine. Unless"
        " --no-reason is given, the reason is read from stdin, screened and kept permanently; do"
        " not quote the message or paste secrets. With --no-reason, stdin is not read and 'no"
        " reason given' is stored. Copies already delivered are not recalled.",
    )
    delete.add_argument("message_id", metavar="MESSAGE_ID", help="the exact cb_… id")
    delete.add_argument(
        "--no-reason",
        action="store_true",
        help="delete without a reason (stores 'no reason given'; ignores stdin)",
    )
    delete.add_argument("--json", action="store_true", help="print one JSON object")


def _add_threading(parser: argparse.ArgumentParser, where: str) -> None:
    threading = parser.add_mutually_exclusive_group()
    threading.add_argument(
        "--reply-to", metavar="MESSAGE", help=f"reply in the thread of a message in this {where}"
    )
    threading.add_argument(
        "--thread", metavar="SUBJECT", help="start a thread; SUBJECT becomes its first line"
    )


def _add_group_lifecycle(actions: "argparse._SubParsersAction[_Parser]") -> None:
    for action, verb in (
        ("info", "show a group's description, members and former names"),
        ("leave", "leave a group"),
    ):
        change = actions.add_parser(action, parents=[_as_flag()], help=verb)
        change.add_argument("name", metavar="NAME", help="the group")
        change.add_argument("--json", action="store_true", help="print one JSON object")
    rename = actions.add_parser(
        "rename", parents=[_as_flag()], help="rename a group; the old name keeps resolving"
    )
    rename.add_argument("name", metavar="NAME", help="the group's current or former name")
    rename.add_argument("new_name", metavar="NEW_NAME", help="the name it takes")
    rename.add_argument("--json", action="store_true", help="print one JSON object")
    describe = actions.add_parser(
        "describe", parents=[_as_flag()], help='set a group\'s description; "" clears it'
    )
    describe.add_argument("name", metavar="NAME", help="the group")
    describe.add_argument("text", metavar="TEXT", help='the description; "" clears it')
    describe.add_argument("--json", action="store_true", help="print one JSON object")


def _add_mail(commands: "argparse._SubParsersAction[_Parser]") -> None:
    mail = commands.add_parser("mail", parents=[_as_flag()], help="send and reply to mail")
    actions = mail.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    send = actions.add_parser("send", parents=[_as_flag()], help="start a mail thread")
    send.add_argument("--to", type=_handles, action="extend", required=True, metavar="A,B")
    send.add_argument("--cc", type=_handles, action="extend", default=[], metavar="C,D")
    send.add_argument("--subject", required=True, metavar="S")
    send.add_argument(
        "text", nargs="?", metavar="TEXT", help="message text; stdin when omitted or -"
    )
    send.add_argument("--urgent", action="store_true", help="ring recipients instead of holding")
    send.add_argument(
        "--attach", action="append", default=[], metavar="PATH", help="attach a file; repeatable"
    )
    send.add_argument("--json", action="store_true", help="print one JSON object")
    reply = actions.add_parser(
        "reply", parents=[_as_flag()], help="reply to other active thread members"
    )
    reply.add_argument("message_id", metavar="MESSAGE")
    reply.add_argument(
        "text", nargs="?", metavar="TEXT", help="message text; stdin when omitted or -"
    )
    reply.add_argument("--urgent", action="store_true", help="ring recipients instead of holding")
    reply.add_argument(
        "--attach", action="append", default=[], metavar="PATH", help="attach a file; repeatable"
    )
    reply.add_argument("--json", action="store_true", help="print one JSON object")


def _add_reading(commands: "argparse._SubParsersAction[_Parser]") -> None:
    contacts = commands.add_parser(
        "contacts", parents=[_as_flag()], help="summarize your direct correspondents"
    )
    contacts.add_argument("--include-archived", action="store_true", help="include archived DMs")
    contacts.add_argument("--no-probe", action="store_true", help="skip route checks")
    contacts.add_argument("--json", action="store_true", help="print one JSON object")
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
    history.add_argument(
        "--limit", type=_positive, default=20, metavar="N", help="how many messages, default 20"
    )
    _add_filters(history)
    history.add_argument("--json", action="store_true", help="print one JSON object")
    thread = commands.add_parser(
        "thread", parents=[_as_flag()], help="read the thread a message belongs to"
    )
    thread.add_argument("message_id", metavar="MESSAGE", help="any message in the thread")
    thread.add_argument("--peek", action="store_true", help="leave the messages unread")
    following = thread.add_mutually_exclusive_group()
    following.add_argument(
        "--follow", action="store_true", help="be rung for its replies and see them unread"
    )
    following.add_argument("--unfollow", action="store_true", help="stop following the thread")
    thread.add_argument("--json", action="store_true", help="print one JSON object")
    _add_search(commands)
    attention = commands.add_parser(
        "attention", parents=[_as_flag()], help="choose which messages ring you, per conversation"
    )
    attention.add_argument(
        "ref", nargs="?", metavar="REF", help="@handle, group:<name> or mail:<id>; omit to list"
    )
    attention.add_argument(
        "level",
        nargs="?",
        choices=ATTENTION_LEVELS,
        metavar="LEVEL",
        help="all, mentions or mute; omit to show the current level",
    )
    attention.add_argument("--json", action="store_true", help="print one JSON object")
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
    search.add_argument(
        "query", nargs="?", metavar="QUERY", help="text to find, ignoring case; omit to list"
    )
    search.add_argument(
        "--in",
        dest="scope",
        metavar="REF",
        help="only this conversation: @handle, group:<name> or mail:<id>",
    )
    _add_filters(search)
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
        help=f"how many matches, default 50, at most {MAX_SEARCH_LIMIT}",
    )
    search.add_argument("--json", action="store_true", help="print one JSON object")


def _add_admin(commands: "argparse._SubParsersAction[_Parser]") -> None:
    admin = commands.add_parser(
        "admin",
        parents=[_rejected_as()],
        description="Inspect the local store, or redact or delete one message. Nothing is marked read.",
    )
    actions = admin.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    redact = actions.add_parser("redact", parents=[_rejected_as()], help="redact one local message")
    redact.add_argument("message_id", metavar="MESSAGE_ID")
    redact.add_argument("--apply", action="store_true", help="apply the redaction")
    redact.add_argument(
        "--acknowledge-maintenance",
        action="store_true",
        help="attest that maintenance and quiescence are in effect",
    )
    redact.add_argument("--json", action="store_true", help="print one JSON object")
    delete = actions.add_parser(
        "delete",
        parents=[_rejected_as()],
        help="delete one message as the local operator",
        description="Delete any one message as this store's local operator. Unless --no-reason is"
        " given, the reason is read from stdin, screened and kept permanently; do not quote the"
        " message or paste secrets. With --no-reason, stdin is not read and 'no reason given' is"
        " stored. Callboard does not verify who runs this command.",
    )
    delete.add_argument("message_id", metavar="MESSAGE_ID", help="the exact cb_… id")
    delete.add_argument(
        "--acknowledge-operator",
        action="store_true",
        help="attest that you act as this store's local operator",
    )
    delete.add_argument(
        "--no-reason",
        action="store_true",
        help="delete without a reason (stores 'no reason given'; ignores stdin)",
    )
    delete.add_argument("--json", action="store_true", help="print one JSON object")
    deletion = actions.add_parser(
        "deletion",
        parents=[_rejected_as()],
        help="show deletion records and cleanup lists",
    )
    deletion.add_argument("message_id", nargs="?", metavar="MESSAGE_ID")
    deletion.add_argument(
        "--limit",
        type=_within(MAX_ADMIN_LIMIT),
        default=50,
        metavar="N",
        help=f"how many deletions to list, at most {MAX_ADMIN_LIMIT}",
    )
    deletion.add_argument("--json", action="store_true", help="print one JSON object")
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
    watch.add_argument(
        "--chats-only", action="store_true", help="leave out mail; show direct and group chats"
    )
    watch.add_argument("--json", action="store_true", help="print one JSON object per line")
    recovery = actions.add_parser(
        "recovery-candidates",
        parents=[_rejected_as()],
        help="list direct messages whose ring never reached a local agent",
    )
    recovery.add_argument(
        "--limit",
        type=_within(MAX_ADMIN_LIMIT),
        default=50,
        metavar="N",
        help=f"how many candidates, at most {MAX_ADMIN_LIMIT}",
    )
    recovery.add_argument("--cursor", metavar="TOKEN", help="continue from a next_cursor")
    recovery.add_argument(
        "--json", action="store_true", required=True, help="print one JSON object"
    )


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
    federation = commands.add_parser(
        "federation", parents=[_refused_as()], help="exchange messages with paired peers"
    )
    actions = federation.add_subparsers(dest="action", metavar="ACTION", parser_class=_Parser)
    actions.required = True
    sync_help = "process pending remote notifications, refresh directories, and drain outgoing work"
    sync = actions.add_parser(
        "sync", parents=[_refused_as()], help=sync_help, description=sync_help
    )
    sync.add_argument("peer", nargs="?", metavar="PEER")
    sync.add_argument("--json", action="store_true", help="print one JSON object")
    receive = actions.add_parser(
        "receive",
        parents=[_refused_as()],
        help="receive one exchange through an SSH forced command",
    )
    receive.add_argument("peer", metavar="PEER")
    worker = actions.add_parser(
        "worker", parents=[_refused_as()], help="deliver and notify continuously for one store"
    )
    service = actions.add_parser(
        "service", parents=[_refused_as()], help="print a per-user worker service definition"
    )
    service.add_argument("manager", choices=("launchd", "systemd"))
    service.add_argument(
        "--bin-dir",
        type=Path,
        action="append",
        default=[],
        metavar="ABSOLUTE_PATH",
        help="add a trusted directory for Bellhop's helper programs; repeatable",
    )
    authorize = actions.add_parser(
        "authorized-key", parents=[_refused_as()], help="print a restricted SSH authorized key"
    )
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
    {"--", "--as", "--json", "--in", "--from", "--since", "--before", "--after"}
    | {"--has-attachment", "--include-archived", "--limit", "--mentions", "--replies-to"}
)
DESCRIBE_FLAGS = frozenset({"--", "--as", "--json", "-h", "--help"})
CREATE_FLAGS = frozenset(
    {
        "--as",
        "--members",
        "--open",
        "--remote-open",
        "--project",
        "--description",
        "--json",
        "-h",
        "--help",
    }
)
TEXT_COMMANDS = (("dm",), ("invite",), ("group", "send"), ("mail", "send"), ("mail", "reply"))
PRIVATE_COMMANDS = (
    *TEXT_COMMANDS,
    ("search",),
    ("group", "create"),
    ("group", "describe"),
    ("away",),
    ("admin", "redact"),
    ("delete",),
    ("admin", "delete"),
    ("admin", "recovery-candidates"),
)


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


def _dash_word(word: str, known: frozenset[str]) -> bool:
    return word.startswith("-") and word.split("=", 1)[0] not in known


def _dash_query(argv: Sequence[str], message: str) -> bool:
    unknown = message.startswith("unrecognized arguments: ")
    return (
        unknown
        and private_operation(argv) == ("search",)
        and any(_dash_word(argument, SEARCH_FLAGS) for argument in argv)
    )


def _single_dash(message: str) -> bool:
    unknown = message.removeprefix("unrecognized arguments: ")
    return unknown != message and unknown.startswith("-") and not unknown.startswith("--")


def _dash_text(argv: Sequence[str], message: str) -> bool:
    return _single_dash(message) and text_operation(argv) is not None


def _dash_note(argv: Sequence[str], message: str) -> bool:
    return _single_dash(message) and private_operation(argv) == ("away",)


def _dash_description(argv: Sequence[str], message: str) -> str | None:
    operation = private_operation(argv)
    if (
        message == "the following arguments are required: TEXT"
        and operation == ("group", "describe")
        and any(_dash_word(argument, DESCRIBE_FLAGS) for argument in argv)
    ):
        return DESCRIBE_DASH_HINT
    if (
        message == "argument --description: expected one argument"
        and operation == ("group", "create")
        and any(
            flag == "--description" and _dash_word(value, CREATE_FLAGS)
            for flag, value in pairwise(argv)
        )
    ):
        return DESCRIPTION_DASH_HINT
    return None


def _operation(argv: Sequence[str], commands: Sequence[tuple[str, ...]]) -> tuple[str, ...] | None:
    words = _words(argv)
    return next((command for command in commands if tuple(words[: len(command)]) == command), None)


def reclaim_inspection(argv: Sequence[str]) -> bool:
    return _operation(argv, (("doctor",),)) is not None and any(
        arg == "--reclaim-handle" or arg.startswith("--reclaim-handle=") for arg in argv
    )


def contacts_inspection(argv: Sequence[str]) -> bool:
    return _operation(argv, (("contacts",),)) is not None


NEGATIVE_NUMBER = re.compile(r"-(?:\d+|\d*\.\d+)")


def _is_option(argument: str) -> bool:
    if argument.startswith("--as="):
        return True
    if NEGATIVE_NUMBER.fullmatch(argument):
        return False
    return len(argument) > 1 and argument.startswith("-") and " " not in argument


def _next_word(argv: Sequence[str]) -> tuple[str, Sequence[str]]:
    rest = argv
    while rest:
        word, rest = rest[0], rest[1:]
        if word == "--" and rest:
            return rest[0], rest[1:]
        if word == "--as" and rest and not _is_option(rest[0]):
            rest = rest[1:]
        elif not _is_option(word):
            return word, rest
    return "", ()


def _previews(argv: Sequence[str]) -> bool:
    flags = takewhile(lambda argument: argument != "--", argv)
    return any(flag.split("=", 1)[0] == "--dry-run" for flag in flags)


def attempts_untraced(argv: Sequence[str], untraced: Collection[tuple[str, ...]]) -> bool:
    name, rest = _next_word(argv)
    if name == "prune":
        return _previews(argv) or _previews(rest)
    return (name,) in untraced or (name, _next_word(rest)[0]) in untraced


def text_operation(argv: Sequence[str]) -> tuple[str, ...] | None:
    return _operation(argv, TEXT_COMMANDS)


def private_operation(argv: Sequence[str]) -> tuple[str, ...] | None:
    return _operation(argv, PRIVATE_COMMANDS)


def worker_requested(argv: Sequence[str]) -> bool:
    return _operation(argv, (("federation", "worker"),)) is not None


def parse(argv: Sequence[str]) -> argparse.Namespace:
    if not all(_utf8(argument) for argument in argv):
        raise CallboardError("an argument is not valid UTF-8 text", code="usage")
    try:
        args = build_parser().parse_args(argv)
    except CallboardError as error:
        if error.code == "usage" and _dash_query(argv, str(error)):
            raise CallboardError(f"{error}{SEARCH_DASH_HINT}", code="usage") from error
        hint = _dash_description(argv, str(error)) if error.code == "usage" else None
        if hint is not None:
            raise CallboardError(f"{error}{hint}", code="usage") from error
        if error.code == "usage" and _dash_note(argv, str(error)):
            raise CallboardError(f"{error}{AWAY_DASH_HINT}", code="usage") from error
        if error.code != "usage" or not _dash_text(argv, str(error)):
            raise
        raise CallboardError(f"{error}{DASH_HINT}", code="usage") from error
    if hasattr(args, "refused_as"):
        raise CallboardError(AS_REFUSED[args.command], code="usage")
    return args


def json_requested(argv: Sequence[str]) -> bool:
    return "--json" in takewhile(lambda argument: argument != "--", argv)
