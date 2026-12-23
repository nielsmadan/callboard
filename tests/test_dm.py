import os
import sqlite3
import subprocess
import sys

import pytest

from callboard.cli.dispatch import run
from callboard.cli.parsing import ATTENTION_LEVELS
from callboard.models import Runtime
from helpers import Callboard, FakeBellhop, rows, seed

pytestmark = pytest.mark.usefixtures("ringing")


@pytest.fixture(autouse=True)
def people() -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("niels", None))


def _receipts() -> list[tuple[str, str, str, str | None]]:
    return rows("SELECT message_id, recipient, ping, ping_state FROM receipts ORDER BY rowid")


def test_dm_stores_the_message_and_a_pending_idle_receipt(cb: Callboard) -> None:
    result = cb("--as", "enki", "dm", "nanna", "hello")
    assert result == (0, "sent cb_000000000001 to @nanna\n", "")
    assert rows("SELECT id, kind, created_by FROM conversations") == [
        ("dm:enki:nanna", "dm", "enki")
    ]
    assert rows("SELECT handle, role FROM members ORDER BY handle") == [
        ("enki", "member"),
        ("nanna", "member"),
    ]
    assert rows("SELECT id, conversation_id, sender, body, parent_id FROM messages") == [
        ("cb_000000000001", "dm:enki:nanna", "enki", "hello", None)
    ]
    assert _receipts() == [("cb_000000000001", "nanna", "idle", "pending")]


def test_dm_creates_the_conversation_once_in_either_direction(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "one").code == 0
    assert cb("--as", "nanna", "dm", "@enki", "two").code == 0
    assert rows("SELECT id FROM conversations") == [("dm:enki:nanna",)]
    assert rows("SELECT conversation_id, sender FROM messages ORDER BY seq") == [
        ("dm:enki:nanna", "enki"),
        ("dm:enki:nanna", "nanna"),
    ]


@pytest.mark.parametrize(
    ("flags", "recipient", "receipt"),
    [
        (["--now"], "nanna", ("nanna", "now", "pending")),
        (["--no-ping"], "nanna", ("nanna", "none", None)),
        ([], "niels", ("niels", "none", None)),
    ],
)
def test_ping_level_follows_flags_and_route(
    cb: Callboard, flags: list[str], recipient: str, receipt: tuple[str, str, str | None]
) -> None:
    assert cb("--as", "enki", "dm", recipient, "hi", *flags).code == 0
    assert [row[1:] for row in _receipts()] == [receipt]


def test_now_and_no_ping_together_are_a_usage_error(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "hi", "--now", "--no-ping").code == 2


def test_text_comes_from_stdin_when_omitted(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", stdin="first\nsecond\n").code == 0
    assert rows("SELECT body FROM messages") == [("first\nsecond",)]


@pytest.mark.parametrize(
    "command",
    [
        ("dm", "nanna"),
        ("group", "send", "crew"),
        ("mail", "send", "--to", "nanna", "--subject", "S"),
        ("mail", "reply", "cb_000000000001"),
    ],
)
def test_a_dash_reads_the_text_from_stdin(cb: Callboard, command: tuple[str, ...]) -> None:
    cb("--as", "nanna", "mail", "send", "--to", "enki", "--subject", "S", "hi")
    cb("--as", "enki", "group", "create", "crew", "--members", "nanna")
    result = cb("--as", "enki", *command, "-", stdin="first\nsecond\n")
    assert (result.code, result.err) == (0, "")
    assert rows("SELECT body FROM messages ORDER BY seq DESC LIMIT 1") == [("first\nsecond",)]


@pytest.mark.parametrize(("text", "stdin"), [((), "-\n"), (("-",), " - \n"), ((" -",), "")])
def test_a_body_that_is_only_a_dash_is_refused(
    cb: Callboard, text: tuple[str, ...], stdin: str
) -> None:
    result = cb("--as", "enki", "dm", "nanna", "--", *text, stdin=stdin)
    assert result.code == 2
    assert "the message is only '-'" in result.err
    assert rows("SELECT count(*) FROM messages") == [(0,)]


@pytest.mark.parametrize("stdin", ["", "  \n\n"])
def test_an_empty_body_is_a_usage_error_and_stores_nothing(cb: Callboard, stdin: str) -> None:
    result = cb("--as", "enki", "dm", "nanna", stdin=stdin)
    assert result == (2, "", "callboard: empty message; pass TEXT or pipe it on stdin\n")
    assert rows("SELECT count(*) FROM messages") == [(0,)]


def test_stdin_that_is_not_utf8_is_a_usage_error(cb: Callboard) -> None:
    def undecodable() -> str:
        return b"\xff\xfe".decode("utf-8")

    runtime = Runtime(os.environ, lambda: "t", lambda: "000000000001", undecodable)
    assert run(["--as", "enki", "dm", "nanna"], runtime) == 2
    assert rows("SELECT count(*) FROM messages") == [(0,)]


def test_a_failure_after_storing_reports_the_stored_message(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> object:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr("callboard.cli.chat.receipts_of", broken)
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    payload = result.json()
    assert (result.code, payload["status"], payload["error"]) == (
        1,
        "error",
        {
            "code": "store_unavailable",
            "message": "stored cb_000000000001, then failed: disk I/O error",
        },
    )
    assert payload["message"]["id"] == "cb_000000000001"
    assert rows("SELECT id FROM messages") == [("cb_000000000001",)]


def test_dm_to_yourself_is_a_usage_error(cb: Callboard) -> None:
    result = cb("--as", "enki", "dm", "enki", "hi")
    assert result == (2, "", "callboard: cannot send a direct message to yourself\n")


def test_dm_to_an_unknown_handle_stores_nothing(cb: Callboard) -> None:
    result = cb("--as", "enki", "dm", "ghost", "hi")
    assert result == (3, "", "callboard: no participant 'ghost'\n")
    assert rows("SELECT count(*) FROM conversations") == [(0,)]


def test_reply_to_stores_the_parent(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "question").code == 0
    assert cb("--as", "nanna", "dm", "enki", "answer", "--reply-to", "cb_000000000001").code == 0
    assert rows("SELECT id, parent_id FROM messages ORDER BY seq") == [
        ("cb_000000000001", None),
        ("cb_000000000002", "cb_000000000001"),
    ]


def test_reply_to_a_message_in_another_conversation_is_refused(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "niels", "elsewhere").code == 0
    result = cb("--as", "enki", "dm", "nanna", "hi", "--reply-to", "cb_000000000001")
    assert result == (
        2,
        "",
        "callboard: --reply-to: cb_000000000001 is in another conversation (dm:enki:niels)\n",
    )
    assert rows("SELECT count(*) FROM messages") == [(1,)]


def test_reply_to_an_unknown_message_is_not_found(cb: Callboard) -> None:
    result = cb("--as", "enki", "dm", "nanna", "hi", "--reply-to", "cb_0000000000ff")
    assert result == (3, "", "callboard: --reply-to: no message cb_0000000000ff\n")


def test_two_concurrent_first_sends_create_one_conversation() -> None:
    def send(sender: str, recipient: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-m", "callboard", "--as", sender, "dm", recipient, "hi"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ),
        )

    processes = [send(*pair) for _ in range(4) for pair in (("enki", "nanna"), ("nanna", "enki"))]
    results = [(process.wait(timeout=60), process.communicate()[1]) for process in processes]
    assert results == [(0, "")] * 8
    assert rows("SELECT id FROM conversations") == [("dm:enki:nanna",)]
    assert rows("SELECT count(*) FROM members") == [(2,)]
    assert rows("SELECT count(*) FROM messages") == [(8,)]


def test_as_works_after_the_command_too(cb: Callboard) -> None:
    assert cb("dm", "nanna", "hi", "--as", "enki") == (0, "sent cb_000000000001 to @nanna\n", "")
    assert cb("group", "create", "ops", "--members", "nanna", "--as", "niels").code == 0
    assert cb("group", "send", "ops", "@nanna", "--as", "niels").code == 0
    assert rows("SELECT sender FROM messages ORDER BY seq") == [("enki",), ("niels",)]
    assert cb("inbox", "--json", "--as", "nanna").json()["conversations"][0]["ref"] == "group:ops"


def test_a_muted_dm_records_no_ping_and_stays_unread(cb: Callboard, ringing: FakeBellhop) -> None:
    assert cb("--as", "enki", "dm", "nanna", "first").code == 0
    assert cb("--as", "nanna", "attention", "@enki", "mute") == (
        0,
        "attention for @enki: mute\n",
        "",
    )
    calls = len(ringing.calls())
    assert cb("--as", "enki", "dm", "nanna", "second").code == 0
    assert _receipts()[-1] == ("cb_000000000002", "nanna", "none", None)
    assert len(ringing.calls()) == calls
    assert cb("--as", "nanna", "inbox").out == "@enki  2 unread\n"


def test_dm_now_rings_through_mute(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention", "@enki", "mute").code == 0
    assert cb("--as", "enki", "dm", "nanna", "wake up", "--now").code == 0
    assert _receipts() == [("cb_000000000001", "nanna", "now", "pending")]


@pytest.mark.parametrize(
    ("text", "flags", "ping", "state"),
    [
        ("plain", [], "none", None),
        ("plain", ["--now"], "now", "pending"),
        ("@nanna look", [], "idle", "pending"),
    ],
)
def test_dm_under_mentions_rings_only_a_mention_or_now(
    cb: Callboard, text: str, flags: list[str], ping: str, state: str | None
) -> None:
    assert cb("--as", "nanna", "attention", "@enki", "mentions").code == 0
    assert cb("--as", "enki", "dm", "nanna", text, *flags).code == 0
    assert _receipts() == [("cb_000000000001", "nanna", ping, state)]


def test_no_ping_under_all_stays_silent(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention", "@enki", "all").code == 0
    assert cb("--as", "enki", "dm", "nanna", "@nanna quiet", "--no-ping").code == 0
    assert _receipts() == [("cb_000000000001", "nanna", "none", None)]


def test_attention_on_a_new_handle_creates_the_dm(cb: Callboard) -> None:
    result = cb("--as", "enki", "attention", "@nanna", "mute", "--json")
    assert result.json() == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "ref": "@nanna",
        "conversation_id": "dm:enki:nanna",
        "level": "mute",
        "default": False,
    }
    assert rows("SELECT id, kind, created_by FROM conversations") == [
        ("dm:enki:nanna", "dm", "enki")
    ]
    assert rows("SELECT handle, attention FROM members ORDER BY handle") == [
        ("enki", "mute"),
        ("nanna", None),
    ]


def test_attention_shows_the_default_level_of_a_dm(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "hi").code == 0
    assert cb("--as", "nanna", "attention", "@enki") == (
        0,
        "attention for @enki: all (default)\n",
        "",
    )


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["attention", "@enki", "mute"],
            (2, "", "callboard: there is no direct chat with yourself\n"),
        ),
        (["attention", "@ghost", "mute"], (3, "", "callboard: no participant 'ghost'\n")),
        (["attention", "@ghost"], (3, "", "callboard: no participant 'ghost'\n")),
        (
            ["attention", "cb_000000000001", "mute"],
            (
                2,
                "",
                (
                    "callboard: 'cb_000000000001' is not a conversation;"
                    " use @handle, group:<name> or mail:<id>\n"
                ),
            ),
        ),
        (
            ["attention", "nanna", "mute"],
            (
                2,
                "",
                (
                    "callboard: 'nanna' is not a conversation;"
                    " use @handle, group:<name> or mail:<id>\n"
                ),
            ),
        ),
    ],
)
def test_attention_refuses_what_is_not_your_conversation(
    cb: Callboard, argv: list[str], expected: tuple[int, str, str]
) -> None:
    assert cb("--as", "enki", *argv) == expected
    assert rows("SELECT count(*) FROM conversations") == [(0,)]


def test_attention_shows_the_default_for_a_dm_not_yet_started(cb: Callboard) -> None:
    assert cb("--as", "enki", "attention", "@nanna") == (
        0,
        "attention for @nanna: all (default)\n",
        "",
    )
    assert rows("SELECT count(*) FROM conversations") == [(0,)]


def test_attention_takes_only_a_known_level(cb: Callboard) -> None:
    result = cb("--as", "enki", "attention", "@nanna", "loud")
    prefix = "callboard: argument LEVEL: invalid choice: 'loud' (choose from "
    # Some CPython 3.12/3.13 patch releases print argparse choices bare; others quote them.
    assert result.code == 2
    assert result.err in {
        prefix + ", ".join(map(repr, ATTENTION_LEVELS)) + ")\n",
        prefix + ", ".join(ATTENTION_LEVELS) + ")\n",
    }
