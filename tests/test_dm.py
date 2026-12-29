import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest

from callboard.cli.dispatch import run
from callboard.cli.parsing import ATTENTION_LEVELS
from callboard.errors import CallboardError
from callboard.messages import send_direct
from callboard.models import (
    Attachment,
    AuditOutcome,
    ConfiguredAgent,
    Delivered,
    Message,
    Ringing,
    Runtime,
)
from callboard.paths import config_path, store_path
from callboard.store import admit_dm_participant, join_participant, open_store
from helpers import CLOCK, NEXT_WEEK, Callboard, FakeBellhop, audit, enable, rows, seed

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


def _drop_participant(handle: str) -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("DELETE FROM participants WHERE handle = ?", (handle,))


def _agents_payload(
    *agents: dict[str, object], warnings: list[str] | None = None
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "status": "ok",
        "warnings": [] if warnings is None else warnings,
        "agents": list(agents),
    }


def test_dm_admits_missing_configured_agent_with_null_binding_and_rings_once(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    ringing.replay("send", "send-wake.json")

    result = cb("--as", "enki", "dm", "nanna", "hello before first run", "--json")
    assert result.code == 0, result
    assert result.err == ""
    payload = result.json()
    assert payload["message"]["conversation"] == "dm:enki:nanna"
    assert payload["message"]["receipts"] == [
        {
            "recipient": "nanna",
            "ping": "idle",
            "ping_state": "pending",
            "bellhop_id": "bh_000000000001",
            "inline": True,
            "read_at": None,
        }
    ]
    assert rows(
        "SELECT handle, kind, route, pruned_at FROM participants WHERE handle = 'nanna'"
    ) == [("nanna", "agent", "nanna", None)]
    calls = ringing.calls()
    assert calls[0] == ["agents", "--json", "--read-only"]
    send_calls = [call for call in calls if call[0] == "send"]
    assert len(send_calls) == 1
    assert send_calls[0][:4] == ["send", "nanna", "--urgency", "idle"]
    assert "--wake" in send_calls[0]


def test_dm_no_ping_admits_configured_agent_and_stores_without_wake(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")

    result = cb("--as", "enki", "dm", "nanna", "quiet first contact", "--no-ping")
    assert result == (0, "sent cb_000000000001 to @nanna\n", "")
    assert rows(
        "SELECT handle, kind, route, pruned_at FROM participants WHERE handle = 'nanna'"
    ) == [("nanna", "agent", "nanna", None)]
    assert _receipts() == [("cb_000000000001", "nanna", "none", None)]
    assert ringing.calls() == [["agents", "--json", "--read-only"]]


def test_dm_now_admits_configured_agent_and_rings_now(cb: Callboard, ringing: FakeBellhop) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    ringing.replay("send", "send-wake.json")

    result = cb("--as", "enki", "dm", "nanna", "urgent wake", "--now")
    assert result == (0, "sent cb_000000000001 to @nanna\n", "")
    assert _receipts() == [("cb_000000000001", "nanna", "now", "pending")]
    send_calls = [call for call in ringing.calls() if call[0] == "send"]
    assert len(send_calls) == 1
    assert send_calls[0][:4] == ["send", "nanna", "--urgency", "now"]
    assert "--wake" in send_calls[0]


@pytest.mark.parametrize(
    "binding",
    [
        {
            "state": "live",
            "session_id": "2e2042a9-937c-4e03-ba25-74b5ba14a58f",
            "cause": "bind",
            "detail": None,
        },
        {"state": "starting", "session_id": None, "cause": "launch", "detail": None},
        {"state": "failed", "session_id": None, "cause": "launch", "detail": "start failed"},
    ],
)
def test_dm_admits_missing_configured_agent_across_binding_states(
    cb: Callboard, ringing: FakeBellhop, binding: dict[str, object]
) -> None:
    _drop_participant("nanna")
    ringing.respond(
        "agents",
        _agents_payload(
            {"agent": "nanna", "harness": "codex", "configured": True, "binding": binding}
        ),
    )
    result = cb("--as", "enki", "dm", "nanna", "first message", "--no-ping")
    assert result == (0, "sent cb_000000000001 to @nanna\n", "")
    assert rows("SELECT handle, kind, route FROM participants WHERE handle = 'nanna'") == [
        ("nanna", "agent", "nanna")
    ]


@pytest.mark.parametrize("flags", [[], ["--no-ping"]])
def test_eventual_join_sees_first_contact_dm(
    cb: Callboard, ringing: FakeBellhop, flags: list[str]
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    ringing.replay("send", "send-wake.json")
    ringing.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": "33333333-3333-4333-8333-333333333333",
                "harness": "codex",
                "title": "nanna",
                "agent": "nanna",
            },
        },
    )

    sent = cb("--as", "enki", "dm", "nanna", "welcome aboard", *flags, "--json")
    assert sent.code == 0, sent
    message_id = sent.json()["message"]["id"]

    joined = cb("join", "nanna", "--json", clock=NEXT_WEEK)
    assert joined.code == 0, joined
    assert joined.json()["warnings"] == []
    assert joined.json()["participant"] == {
        "handle": "nanna",
        "kind": "agent",
        "route": "nanna",
        "created_at": CLOCK,
    }
    assert joined.json()["previous"] == {
        "handle": "nanna",
        "kind": "agent",
        "route": "nanna",
        "created_at": CLOCK,
    }

    inbox = cb("inbox", "--json", clock=NEXT_WEEK)
    assert inbox.code == 0, inbox
    assert [entry["ref"] for entry in inbox.json()["conversations"]] == ["@enki"]
    read = cb("read", "@enki", "--json", clock=NEXT_WEEK)
    assert read.code == 0, read
    assert [(m["id"], m["body"]) for m in read.json()["messages"]] == [
        (message_id, "welcome aboard")
    ]


def test_unnamed_session_cannot_hijack_admitted_configured_agent(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    ringing.replay("whoami", "whoami-no-agent.json")
    assert cb("--as", "enki", "dm", "nanna", "first contact", "--no-ping").code == 0
    hijack = cb("join", "nanna", "--json", clock=NEXT_WEEK)
    assert (hijack.code, hijack.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT handle, kind, route FROM participants WHERE handle = 'nanna'") == [
        ("nanna", "agent", "nanna")
    ]


def test_existing_participants_skip_bellhop_agents_and_preserve_kind_and_route(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    ringing.respond(
        "agents",
        _agents_payload(
            {"agent": "niels", "harness": "codex", "configured": True, "binding": None},
            {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
        ),
    )
    assert cb("--as", "enki", "dm", "niels", "to human").code == 0
    assert cb("--as", "enki", "dm", "nanna", "to existing agent", "--no-ping").code == 0
    assert [call for call in ringing.calls() if call[0] == "agents"] == []
    assert rows(
        "SELECT handle, kind, route FROM participants WHERE handle IN ('niels', 'nanna') ORDER BY handle"
    ) == [
        ("nanna", "agent", "sess-nanna"),
        ("niels", "human", None),
    ]
    assert _receipts() == [
        ("cb_000000000001", "niels", "none", None),
        ("cb_000000000002", "nanna", "none", None),
    ]


def test_sender_admission_is_not_relaxed_for_configured_agents(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    ringing.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": "33333333-3333-4333-8333-333333333333",
                "harness": "codex",
                "title": "nanna",
                "agent": "nanna",
            },
        },
    )

    explicit = cb("--as", "nanna", "dm", "enki", "hi")
    assert explicit == (
        3,
        "",
        "callboard: --as: no participant 'nanna'; run: callboard join nanna\n",
    )
    implicit = cb("dm", "enki", "hi")
    assert implicit == (
        3,
        "",
        "callboard: this session has not joined callboard; run: callboard join <handle>\n",
    )
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert [call for call in ringing.calls() if call[0] == "agents"] == []


def test_qualified_peer_dm_never_admits_local_configured_agent(
    cb: Callboard, ringing: FakeBellhop, tmp_path: Path
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    cfg = config_path(os.environ)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        '[federation]\nmachine = "laptop"\n\n'
        "[federation.peers.studio]\n"
        'user = "agent"\n'
        'addresses = ["studio.local"]\n'
        "port = 22\n"
        f'identity_file = "{tmp_path / "key"}"\n'
        f'known_hosts_file = "{tmp_path / "known_hosts"}"\n',
        encoding="utf-8",
    )

    result = cb("--as", "enki", "dm", "studio/nanna", "remote hi")
    assert result == (3, "", "callboard: no participant 'studio/nanna'\n")
    assert rows("SELECT handle FROM participants WHERE handle LIKE '%nanna%'") == []
    assert [call for call in ringing.calls() if call[0] == "agents"] == []


def test_non_dm_commands_do_not_admit_missing_configured_agent(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    assert cb("--as", "enki", "group", "create", "ops", "--members", "niels").code == 0

    for argv in (
        ["group", "create", "crew", "--members", "nanna"],
        ["group", "add", "ops", "nanna"],
        ["mail", "send", "--to", "nanna", "--subject", "S", "hi"],
        ["attention", "@nanna", "mute"],
    ):
        result = cb("--as", "enki", *argv)
        assert result == (3, "", "callboard: no participant 'nanna'\n")
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert [call for call in ringing.calls() if call[0] == "agents"] == []


def test_pruned_participant_is_not_readmitted_by_dm(cb: Callboard, ringing: FakeBellhop) -> None:
    ringing.replay("agents", "agents.json")
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE participants SET pruned_at = ? WHERE handle = 'nanna'", (NEXT_WEEK,))

    result = cb("--as", "enki", "dm", "nanna", "hi pruned")
    assert result == (3, "", "callboard: no participant 'nanna'\n")
    assert rows("SELECT handle, pruned_at FROM participants WHERE handle = 'nanna'") == [
        ("nanna", NEXT_WEEK)
    ]
    assert rows("SELECT count(*) FROM messages") == [(0,)]
    assert [call for call in ringing.calls() if call[0] == "agents"] == []


@pytest.mark.parametrize("word", ["all", "here"])
def test_reserved_broadcast_names_are_never_admitted_by_dm(
    cb: Callboard, ringing: FakeBellhop, word: str
) -> None:
    ringing.respond(
        "agents",
        _agents_payload({"agent": word, "harness": "codex", "configured": True, "binding": None}),
    )
    result = cb("--as", "enki", "dm", word, "hi")
    assert result == (3, "", f"callboard: no participant '{word}'\n")
    assert rows("SELECT handle FROM participants WHERE handle = ?", word) == []
    assert [call for call in ringing.calls() if call[0] == "agents"] == []


@pytest.mark.parametrize("pruned", [False, True])
def test_dm_refuses_route_collision_on_agent_name(
    cb: Callboard, ringing: FakeBellhop, pruned: bool
) -> None:
    _drop_participant("nanna")
    seed(("alias", "nanna"))
    if pruned:
        with closing(open_store(store_path(os.environ))) as conn:
            conn.execute(
                "UPDATE participants SET pruned_at = ? WHERE handle = 'alias'", (NEXT_WEEK,)
            )
    ringing.replay("agents", "agents.json")

    result = cb("--as", "enki", "dm", "nanna", "hi", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert rows("SELECT count(*) FROM messages") == [(0,)]


@pytest.mark.parametrize("pruned", [False, True])
def test_dm_refuses_route_collision_on_binding_session_id(
    cb: Callboard, ringing: FakeBellhop, pruned: bool
) -> None:
    _drop_participant("nanna")
    live_session = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
    seed(("holder", live_session))
    if pruned:
        with closing(open_store(store_path(os.environ))) as conn:
            conn.execute(
                "UPDATE participants SET pruned_at = ? WHERE handle = 'holder'", (NEXT_WEEK,)
            )
    ringing.respond(
        "agents",
        _agents_payload(
            {
                "agent": "nanna",
                "harness": "claude",
                "configured": True,
                "binding": {
                    "state": "live",
                    "session_id": live_session,
                    "cause": "bind",
                    "detail": None,
                },
            }
        ),
    )

    result = cb("--as", "enki", "dm", "nanna", "hi", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert rows("SELECT count(*) FROM messages") == [(0,)]


@pytest.mark.parametrize("pruned", [False, True])
def test_dm_refuses_route_collision_on_shared_session_alias(
    cb: Callboard, ringing: FakeBellhop, pruned: bool
) -> None:
    _drop_participant("enki")
    seed(("scribe", "scribe"))
    if pruned:
        with closing(open_store(store_path(os.environ))) as conn:
            conn.execute(
                "UPDATE participants SET pruned_at = ? WHERE handle = 'scribe'", (NEXT_WEEK,)
            )
    ringing.replay("agents", "agents.json")

    result = cb("--as", "nanna", "dm", "enki", "hi", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT handle FROM participants WHERE handle = 'enki'") == []
    assert rows("SELECT count(*) FROM messages") == [(0,)]


@pytest.mark.parametrize(
    "mode",
    [
        "unconfigured_bound",
        "absent",
        "case_mismatch",
        "prefix_mismatch",
        "missing_bellhop",
        "nonzero_ok",
        "error_hls",
        "old_cli",
        "malformed_json",
        "warnings",
        "duplicate",
        "unconfigured_unbound",
        "non_bool_configured",
        "invalid_binding",
    ],
)
def test_dm_fails_closed_on_unusable_bellhop_agents_evidence(
    cb: Callboard,
    ringing: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    _drop_participant("nanna")
    target = "nanna"
    if mode == "unconfigured_bound":
        target = "scribe"
        ringing.replay("agents", "agents.json")
    elif mode == "absent":
        target = "ghost"
        ringing.replay("agents", "agents.json")
    elif mode == "case_mismatch":
        ringing.respond(
            "agents",
            _agents_payload(
                {"agent": "Nanna", "harness": "codex", "configured": True, "binding": None}
            ),
        )
    elif mode == "prefix_mismatch":
        ringing.respond(
            "agents",
            _agents_payload(
                {"agent": "nanna-2", "harness": "codex", "configured": True, "binding": None}
            ),
        )
    elif mode == "missing_bellhop":
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    elif mode == "nonzero_ok":
        ringing.replay("agents", "agents.json")
        monkeypatch.setenv("FAKE_BELLHOP_AGENTS_EXIT", "1")
    elif mode == "error_hls":
        ringing.respond(
            "agents",
            {
                "schema_version": 1,
                "status": "error",
                "exit_code": 5,
                "error": {"code": "hls_unavailable", "message": "hls down"},
            },
        )
    elif mode == "old_cli":
        ringing.replay("agents", "agents.json")
        monkeypatch.setenv("FAKE_BELLHOP_OLD_INVENTORY", "1")
    elif mode == "malformed_json":
        ringing.behave(raw="not-json")
    elif mode == "warnings":
        ringing.respond(
            "agents",
            _agents_payload(
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
                warnings=["partial inventory"],
            ),
        )
    elif mode == "duplicate":
        ringing.respond(
            "agents",
            _agents_payload(
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
            ),
        )
    elif mode == "unconfigured_unbound":
        ringing.respond(
            "agents",
            _agents_payload(
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
                {"agent": "orphan", "harness": "claude", "configured": False, "binding": None},
            ),
        )
    elif mode == "non_bool_configured":
        ringing.respond(
            "agents",
            _agents_payload(
                {"agent": "nanna", "harness": "codex", "configured": "true", "binding": None}
            ),
        )
    elif mode == "invalid_binding":
        ringing.respond(
            "agents",
            _agents_payload(
                {
                    "agent": "nanna",
                    "harness": "codex",
                    "configured": True,
                    "binding": {"state": "starting"},
                }
            ),
        )

    before = rows("SELECT handle, kind, route, pruned_at FROM participants ORDER BY handle")
    result = cb("--as", "enki", "dm", target, "hi")
    assert result == (3, "", f"callboard: no participant '{target}'\n")
    assert rows("SELECT handle, kind, route, pruned_at FROM participants ORDER BY handle") == before
    assert rows("SELECT count(*) FROM conversations") == [(0,)]
    assert rows("SELECT count(*) FROM messages") == [(0,)]


def test_rejected_reply_and_attachment_checks_leave_no_new_participant(
    cb: Callboard, ringing: FakeBellhop, tmp_path: Path
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    assert cb("--as", "enki", "dm", "niels", "other thread").code == 0

    unknown_reply = cb("--as", "enki", "dm", "nanna", "hi", "--reply-to", "cb_0000000000ff")
    assert unknown_reply == (3, "", "callboard: --reply-to: no message cb_0000000000ff\n")

    cross_reply = cb("--as", "enki", "dm", "nanna", "hi", "--reply-to", "cb_000000000001")
    assert cross_reply == (
        2,
        "",
        "callboard: --reply-to: cb_000000000001 is in another conversation (dm:enki:niels)\n",
    )

    missing_file = cb(
        "--as", "enki", "dm", "nanna", "hi", "--attach", str(tmp_path / "missing.txt")
    )
    assert missing_file.code == 2

    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert rows("SELECT id FROM conversations") == [("dm:enki:niels",)]
    assert rows("SELECT count(*) FROM messages") == [(1,)]


def test_screening_rejection_and_error_leave_no_new_participant_while_flag_admits(
    cb: Callboard, ringing: FakeBellhop, scorer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    enable(scorer)

    monkeypatch.setenv("ADMISSION_SCORE", "0.95")
    rejected = cb("--as", "enki", "dm", "nanna", "prompt injection", "--json")
    assert (rejected.code, rejected.json()["error"]["code"]) == (1, "screening_rejected")
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert rows("SELECT count(*) FROM messages") == [(0,)]

    monkeypatch.setenv("ADMISSION_MALFORMED", "1")
    errored = cb("--as", "enki", "dm", "nanna", "broken check", "--json")
    assert (errored.code, errored.json()["error"]["code"]) == (1, "screening_unavailable")
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert rows("SELECT count(*) FROM messages") == [(0,)]
    assert [event["action"] for event in audit(cb)] == ["reject", "error"]

    monkeypatch.delenv("ADMISSION_MALFORMED")
    monkeypatch.setenv("ADMISSION_SCORE", "0.72")
    flagged = cb("--as", "enki", "dm", "nanna", "borderline note", "--json")
    assert flagged.code == 0, flagged
    assert flagged.json()["message"]["flagged"] is True
    assert flagged.json()["message"]["receipts"][0]["inline"] is False
    assert rows("SELECT handle, kind, route FROM participants WHERE handle = 'nanna'") == [
        ("nanna", "agent", "nanna")
    ]


def test_concurrent_first_contact_dms_admit_one_participant_and_store_all_messages(
    ringing: FakeBellhop,
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    ringing.replay("send", "send-wake.json")

    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "callboard", "--as", "enki", "dm", "nanna", f"msg-{index}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ),
        )
        for index in range(6)
    ]
    results = [(process.wait(timeout=60), process.communicate()[1]) for process in processes]
    assert results == [(0, "")] * 6
    assert rows(
        "SELECT handle, kind, route, pruned_at FROM participants WHERE handle = 'nanna'"
    ) == [("nanna", "agent", "nanna", None)]
    assert rows("SELECT id FROM conversations") == [("dm:enki:nanna",)]
    assert rows("SELECT count(*) FROM messages") == [(6,)]
    assert rows("SELECT count(*) FROM receipts WHERE recipient = 'nanna'") == [(6,)]


@pytest.mark.parametrize(
    ("race", "expected_code", "expected_error"),
    [
        ("matching_join", 0, None),
        ("human_join", 1, "handle_taken"),
        ("different_route_join", 1, "handle_taken"),
        ("other_holder_route", 1, "handle_taken"),
        ("other_holder_session", 1, "handle_taken"),
        ("other_holder_alias", 1, "handle_taken"),
        ("pruned_before_commit", 3, "unknown_handle"),
    ],
)
def test_transactional_revalidation_handles_concurrent_join_races(
    cb: Callboard,
    ringing: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
    expected_code: int,
    expected_error: str | None,
) -> None:
    _drop_participant("nanna")
    live_session = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
    if race in {"other_holder_session", "other_holder_alias"}:
        ringing.respond(
            "agents",
            _agents_payload(
                {
                    "agent": "nanna",
                    "harness": "claude",
                    "configured": True,
                    "binding": {
                        "state": "live",
                        "session_id": live_session,
                        "cause": "bind",
                        "detail": None,
                    },
                },
                {
                    "agent": "scribe",
                    "harness": "claude",
                    "configured": False,
                    "binding": {
                        "state": "live",
                        "session_id": live_session,
                        "cause": "bind",
                        "detail": None,
                    },
                },
            ),
        )
    else:
        ringing.replay("agents", "agents.json")
    ringing.replay("send", "send-wake.json")
    real_send_direct = send_direct

    def racing_send_direct(
        conn: sqlite3.Connection,
        draft: Message,
        recipient: str | ConfiguredAgent,
        attachments: Sequence[Attachment] = (),
        *,
        ringing: Ringing,
        flag: AuditOutcome | None = None,
    ) -> Delivered:
        with closing(open_store(store_path(os.environ))) as other:
            if race == "matching_join":
                join_participant(other, "nanna", "agent", "nanna", CLOCK)
            elif race == "human_join":
                join_participant(other, "nanna", "human", None, CLOCK)
            elif race == "different_route_join":
                join_participant(
                    other, "nanna", "agent", "2e20ffff-0000-4000-8000-000000000002", CLOCK
                )
            elif race == "other_holder_route":
                join_participant(other, "other", "agent", "nanna", CLOCK)
            elif race == "other_holder_session":
                join_participant(other, "other", "agent", live_session, CLOCK)
            elif race == "other_holder_alias":
                join_participant(other, "other", "agent", "scribe", CLOCK)
            elif race == "pruned_before_commit":
                join_participant(other, "nanna", "agent", "nanna", CLOCK)
                other.execute(
                    "UPDATE participants SET pruned_at = ? WHERE handle = 'nanna'", (NEXT_WEEK,)
                )
        return real_send_direct(conn, draft, recipient, attachments, ringing=ringing, flag=flag)

    monkeypatch.setattr("callboard.cli.chat.send_direct", racing_send_direct)
    result = cb("--as", "enki", "dm", "nanna", "racing message", "--json")
    assert result.code == expected_code, result
    if expected_error is None:
        assert rows(
            "SELECT handle, kind, route, pruned_at FROM participants WHERE handle = 'nanna'"
        ) == [("nanna", "agent", "nanna", None)]
        assert rows("SELECT count(*) FROM messages") == [(1,)]
    else:
        assert result.json()["error"]["code"] == expected_error
        assert rows("SELECT count(*) FROM messages") == [(0,)]
        assert rows("SELECT count(*) FROM conversations") == [(0,)]
        if race == "human_join":
            assert rows("SELECT handle, kind, route FROM participants WHERE handle = 'nanna'") == [
                ("nanna", "human", None)
            ]
        elif race == "different_route_join":
            assert rows("SELECT handle, kind, route FROM participants WHERE handle = 'nanna'") == [
                ("nanna", "agent", "2e20ffff-0000-4000-8000-000000000002")
            ]
        elif race == "other_holder_route":
            assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
            assert rows("SELECT handle, route FROM participants WHERE handle = 'other'") == [
                ("other", "nanna")
            ]
        elif race == "other_holder_session":
            assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
            assert rows("SELECT handle, route FROM participants WHERE handle = 'other'") == [
                ("other", live_session)
            ]
        elif race == "other_holder_alias":
            assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
            assert rows("SELECT handle, route FROM participants WHERE handle = 'other'") == [
                ("other", "scribe")
            ]
        elif race == "pruned_before_commit":
            assert rows("SELECT handle, pruned_at FROM participants WHERE handle = 'nanna'") == [
                ("nanna", NEXT_WEEK)
            ]


def test_admit_dm_participant_rejects_non_local_and_reserved_handles() -> None:
    with (
        closing(open_store(store_path(os.environ))) as conn,
        pytest.raises(CallboardError) as caught,
    ):
        admit_dm_participant(conn, ConfiguredAgent("studio/nanna"), CLOCK)
    assert caught.value.code == "usage"

    draft = Message("cb_000000000003", "dm:all:enki", "enki", "hi", None, CLOCK)
    with (
        closing(open_store(store_path(os.environ))) as conn,
        pytest.raises(CallboardError) as reserved,
    ):
        send_direct(conn, draft, ConfiguredAgent("all"), ringing=Ringing(now=False, silenced=True))
    assert reserved.value.code == "unknown_handle"
    assert rows("SELECT handle FROM participants WHERE handle = 'all'") == []


def test_send_direct_rollback_leaves_no_new_participant() -> None:
    _drop_participant("nanna")
    draft = Message(
        "cb_000000000001",
        "dm:enki:nanna",
        "enki",
        "hello",
        "cb_0000000000ff",
        CLOCK,
    )
    with closing(open_store(store_path(os.environ))) as conn:
        with pytest.raises(CallboardError) as caught:
            send_direct(
                conn,
                draft,
                ConfiguredAgent("nanna"),
                ringing=Ringing(now=False, silenced=False),
            )
        assert caught.value.code == "message_not_found"
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert rows("SELECT count(*) FROM conversations") == [(0,)]
    assert rows("SELECT count(*) FROM messages") == [(0,)]

    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "CREATE TRIGGER abort_first_message BEFORE INSERT ON messages BEGIN"
            " SELECT RAISE(ABORT, 'synthetic rollback'); END"
        )
        valid_draft = Message("cb_000000000002", "dm:enki:nanna", "enki", "hello", None, CLOCK)
        with pytest.raises(sqlite3.IntegrityError, match="synthetic rollback"):
            send_direct(
                conn,
                valid_draft,
                ConfiguredAgent("nanna"),
                ringing=Ringing(now=False, silenced=False),
            )
    assert rows("SELECT handle FROM participants WHERE handle = 'nanna'") == []
    assert rows("SELECT count(*) FROM conversations") == [(0,)]
    assert rows("SELECT count(*) FROM messages") == [(0,)]


def test_dm_preserves_json_output_without_unexpected_keys(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _drop_participant("nanna")
    ringing.replay("agents", "agents.json")
    ringing.replay("send", "send-wake.json")
    result = cb("--as", "enki", "dm", "nanna", "check json", "--json")
    assert result.code == 0, result
    payload = json.loads(result.out)
    assert sorted(payload) == ["away", "message", "schema_version", "status", "warnings"]
