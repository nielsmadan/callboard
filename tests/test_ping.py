import itertools
import json
import os
import select
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, suppress
from pathlib import Path
from typing import Any, TypedDict

import pytest

from callboard import bellhop_client
from callboard.bellhop_client import caller_for
from callboard.config import Federation, Peer
from callboard.mail import mail_level
from callboard.messages import send_direct
from callboard.models import (
    DEFAULT_ATTENTION,
    Attention,
    Away,
    BellhopMessage,
    ConversationKind,
    Ping,
    PingState,
)
from callboard.paths import config_path, store_path
from callboard.ping import (
    REMOTE_RING_LIMIT,
    Ring,
    Rung,
    record,
    ring_notices,
    ring_one,
    ring_remote_messages,
    send_arguments,
    send_worst,
)
from callboard.receipts import attended, ring_level
from callboard.store import (
    Session,
    clear_exact_opencode_holds,
    has_remote_away_rings,
    join_participant,
    open_store,
    pin_machine,
    set_away,
    write,
)
from helpers import (
    CLOCK,
    FAKES,
    Callboard,
    FakeBellhop,
    interruptible_command,
    read_line_before_exit,
    rows,
    seed,
    session_process,
    suppressed_sigint_command,
    wait_for_eof,
)

SESSION = "sess-nanna"


class Behaviour(TypedDict, total=False):
    sleep: float
    exit_code: int
    raw: str


@pytest.fixture(autouse=True)
def people(bellhop: FakeBellhop) -> None:
    seed(("enki", "enki"), ("nanna", SESSION), ("utu", "utu"), ("niels", None))
    bellhop.replay("send", "send-pending.json")


def _send_argv(route: str, level: str, sender: str, key: str, *, wake: bool = True) -> list[str]:
    return [
        "send",
        route,
        "--urgency",
        level,
        *(["--wake"] if wake else []),
        "--or-hold",
        "--from",
        sender,
        "--key",
        key,
        "--confirm",
        "5",
        "--json",
    ]


def _receipt(message_id: str, recipient: str) -> tuple[str | None, str | None, str | None, int]:
    found = rows(
        "SELECT bellhop_id, ping_state, read_at, inline FROM receipts"
        " WHERE message_id = ? AND recipient = ?",
        message_id,
        recipient,
    )
    return found[0]


def test_a_direct_message_rings_at_idle_with_wake_and_the_full_text(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "hello there") == (
        0,
        "sent cb_000000000001 to @nanna\n",
        "",
    )
    assert bellhop.entries() == [
        {
            "argv": _send_argv(SESSION, "idle", "enki", "cb_000000000001:nanna"),
            "stdin": "callboard cb_000000000001 dm from enki: hello there",
        }
    ]
    assert _receipt("cb_000000000001", "nanna") == ("bh_000000000001", "pending", None, 1)


def test_an_inline_ping_shows_control_characters_escaped_and_stores_the_body_as_sent(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    body = "red \x1b[31mtext\x07\tnext\nline\x00end"
    assert cb("--as", "enki", "dm", "nanna", body).code == 0
    assert bellhop.entries()[0]["stdin"] == (
        "callboard cb_000000000001 dm from enki: red \\x1b[31mtext\\x07\tnext\nline\\x00end"
    )
    assert rows("SELECT body FROM messages") == [(body,)]


def test_now_rings_as_an_interrupt(cb: Callboard, bellhop: FakeBellhop) -> None:
    assert cb("--as", "enki", "dm", "nanna", "stop", "--now").code == 0
    assert bellhop.entries() == [
        {
            "argv": _send_argv(SESSION, "now", "enki", "cb_000000000001:nanna"),
            "stdin": "callboard cb_000000000001 dm from enki: stop",
        }
    ]


def test_group_now_interrupts_the_mentioned_member(cb: Callboard, bellhop: FakeBellhop) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu").code == 0
    assert cb("--as", "enki", "group", "send", "ops", "@nanna now please", "--now").code == 0
    assert bellhop.entries() == [
        {
            "argv": _send_argv(SESSION, "now", "enki", "cb_000000000001:nanna"),
            "stdin": "callboard cb_000000000001 group ops from enki: @nanna now please",
        }
    ]


def test_a_mail_reply_rings_with_the_thread_subject(cb: Callboard, bellhop: FakeBellhop) -> None:
    sent = cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", "Plan", "draft")
    assert sent.code == 0
    before = len(bellhop.entries())
    assert cb("--as", "nanna", "mail", "reply", "cb_000000000001", "ok").code == 0
    assert bellhop.entries()[before:] == [
        {
            "argv": _send_argv("enki", "hold", "nanna", "cb_000000000003:enki", wake=False),
            "stdin": 'callboard cb_000000000003 mail "Plan" from nanna (2 chars);'
            " read: callboard read cb_000000000003",
        }
    ]


def test_no_ping_and_routeless_recipients_are_never_rung(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "quiet", "--no-ping").code == 0
    assert cb("--as", "enki", "dm", "niels", "human").code == 0
    assert bellhop.calls() == []


def test_a_group_rings_only_mentions_with_the_group_label(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu,niels").code == 0
    assert cb("--as", "enki", "group", "send", "ops", "@utu please look").code == 0
    assert bellhop.entries() == [
        {
            "argv": _send_argv("utu", "idle", "enki", "cb_000000000001:utu"),
            "stdin": "callboard cb_000000000001 group ops from enki: @utu please look",
        }
    ]


def test_mail_is_a_held_doorbell_without_wake(cb: Callboard, bellhop: FakeBellhop) -> None:
    sent = cb(
        "--as", "enki", "mail", "send", "--to", "nanna", "--subject", "Release plan", "ship it"
    )
    assert sent.code == 0
    assert bellhop.entries() == [
        {
            "argv": _send_argv(SESSION, "hold", "enki", "cb_000000000001:nanna", wake=False),
            "stdin": 'callboard cb_000000000001 mail "Release plan" from enki (7 chars);'
            " read: callboard read cb_000000000001",
        }
    ]
    assert _receipt("cb_000000000001", "nanna")[3] == 0


def test_short_urgent_mail_is_inline(cb: Callboard, bellhop: FakeBellhop) -> None:
    sent = cb(
        "--as", "enki", "mail", "send", "--to", "nanna", "--subject", "Now", "ship", "--urgent"
    )
    assert sent.code == 0
    assert bellhop.entries() == [
        {
            "argv": _send_argv(SESSION, "idle", "enki", "cb_000000000001:nanna"),
            "stdin": 'callboard cb_000000000001 mail "Now" from enki: ship',
        }
    ]


@pytest.mark.parametrize(
    ("length", "inline"),
    [(500, True), (501, False)],
)
def test_the_inline_threshold_is_500_characters(
    cb: Callboard, bellhop: FakeBellhop, length: int, inline: bool
) -> None:
    body = "é" * length
    assert cb("--as", "enki", "dm", "nanna", body).code == 0
    text = bellhop.entries()[0]["stdin"]
    if inline:
        assert text == f"callboard cb_000000000001 dm from enki: {body}"
    else:
        assert text == (
            "callboard cb_000000000001 dm from enki (501 chars);"
            " read: callboard read cb_000000000001"
        )


def test_an_attachment_forces_a_doorbell(
    cb: Callboard, bellhop: FakeBellhop, tmp_path: Path
) -> None:
    files = []
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text(name)
        files += ["--attach", str(tmp_path / name)]
    assert cb("--as", "enki", "dm", "nanna", "see", *files).code == 0
    assert bellhop.entries()[0]["stdin"] == (
        "callboard cb_000000000001 dm from enki (3 chars, 2 attachments);"
        " read: callboard read cb_000000000001"
    )
    assert _receipt("cb_000000000001", "nanna")[3] == 0


def test_a_long_body_counts_with_thousands_separators(cb: Callboard, bellhop: FakeBellhop) -> None:
    assert cb("--as", "enki", "dm", "nanna", "x" * 1840).code == 0
    assert "(1,840 chars)" in bellhop.entries()[0]["stdin"]


def _five_mentions(cb: Callboard) -> None:
    seed(*((f"m{index}", f"route-{index}") for index in range(5)))
    members = ",".join(f"m{index}" for index in range(5))
    assert cb("--as", "enki", "group", "create", "ops", "--members", members).code == 0


def test_mentions_ring_concurrently(cb: Callboard, bellhop: FakeBellhop) -> None:
    _five_mentions(cb)
    bellhop.behave(sleep=0.6)
    started = time.monotonic()
    result = cb("--as", "enki", "group", "send", "ops", "@m0 @m1 @m2 @m3 @m4 go", deadline=10)
    elapsed = time.monotonic() - started
    assert (result.code, result.err) == (0, "")
    assert elapsed < 2.4
    assert sorted(call[1] for call in bellhop.calls()) == [f"route-{index}" for index in range(5)]


def test_a_slow_bellhop_cannot_hold_the_command_past_the_deadline(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _five_mentions(cb)
    bellhop.behave(sleep=5)
    started = time.monotonic()
    result = cb(
        "--as", "enki", "group", "send", "ops", "@m0 @m1 @m2 @m3 @m4 go", "--json", deadline=0.5
    )
    elapsed = time.monotonic() - started
    assert result.code == 0
    assert elapsed < 3
    warnings = result.json()["warnings"]
    assert len(warnings) == 5
    assert all("bellhop send timed out after" in warning for warning in warnings)
    assert rows("SELECT DISTINCT ping_state, bellhop_id FROM receipts WHERE ping != 'none'") == [
        ("pending", None)
    ]


def test_a_confirmed_inline_ping_counts_as_read(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("send", "send-confirmed.json")
    assert cb("--as", "enki", "dm", "nanna", "short").code == 0
    assert _receipt("cb_000000000001", "nanna") == (
        "bh_000000000001",
        "confirmed",
        "2026-11-14T09:00:00Z",
        1,
    )
    assert cb("--as", "nanna", "inbox").out == "no unread messages\n"


def test_a_confirmed_doorbell_is_not_read(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("send", "send-confirmed.json")
    assert cb("--as", "enki", "dm", "nanna", "x" * 600).code == 0
    assert _receipt("cb_000000000001", "nanna") == ("bh_000000000001", "confirmed", None, 0)


def test_a_later_refresh_upgrades_with_one_status_call(cb: Callboard, bellhop: FakeBellhop) -> None:
    assert cb("--as", "enki", "dm", "nanna", "one").code == 0
    assert cb("--as", "enki", "dm", "nanna", "two").code == 0
    assert _receipt("cb_000000000002", "nanna") == ("bh_000000000001", "pending", None, 1)
    bellhop.replay("status", "status-confirmed.json")
    inbox = cb("--as", "nanna", "inbox", "--json")
    assert inbox.json()["conversations"] == []
    assert inbox.json()["warnings"] == []
    status_calls = [call for call in bellhop.calls() if call[0] == "status"]
    assert status_calls == [["status", "bh_000000000001", "--json"]]
    assert _receipt("cb_000000000001", "nanna") == (
        "bh_000000000001",
        "confirmed",
        "2026-11-14T09:00:00Z",
        1,
    )


def test_receipts_refresh_their_message(cb: Callboard, bellhop: FakeBellhop) -> None:
    assert cb("--as", "enki", "dm", "nanna", "one").code == 0
    bellhop.replay("status", "status-confirmed.json")
    receipts = cb("--as", "enki", "receipts", "cb_000000000001", "--json").json()["receipts"]
    assert (receipts[0]["ping_state"], receipts[0]["read_at"]) == (
        "confirmed",
        "2026-11-14T09:00:00Z",
    )


def test_held_or_old_or_unrung_receipts_are_not_refreshed(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    assert cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", "s", "held").code == 0
    assert cb("--as", "enki", "dm", "nanna", "old").code == 0
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        conn.execute(
            "UPDATE messages SET created_at = '2026-11-14T08:40:00Z' WHERE id = 'cb_000000000003'"
        )
        conn.commit()
    assert cb("--as", "enki", "dm", "nanna", "unrung", "--no-ping").code == 0
    bellhop.replay("status", "status.json")
    assert cb("--as", "nanna", "inbox").code == 0
    assert [call for call in bellhop.calls() if call[0] == "status"] == []


@pytest.mark.parametrize(
    ("behaviour", "state", "warning"),
    [
        (
            {
                "raw": json.dumps(
                    {
                        "schema_version": 1,
                        "status": "error",
                        "exit_code": 4,
                        "error": {"code": "no_route", "message": "no usable route"},
                    }
                ),
                "exit_code": 4,
            },
            "failed",
            "ring failed for nanna (cb_000000000001); message stored: bellhop send: no usable route",
        ),
        (
            {
                "raw": json.dumps(
                    {
                        "schema_version": 1,
                        "status": "error",
                        "exit_code": 3,
                        "error": {"code": "target_not_found", "message": "no target sess-nanna"},
                    }
                ),
                "exit_code": 3,
            },
            "failed",
            "ring failed for nanna (cb_000000000001); message stored: bellhop send: no target sess-nanna",
        ),
        (
            {
                "raw": json.dumps(
                    {
                        "schema_version": 1,
                        "status": "error",
                        "exit_code": 2,
                        "error": {"code": "usage", "message": "body longer than 8000 characters"},
                    }
                ),
                "exit_code": 2,
            },
            "pending",
            (
                "ring not sent for nanna (cb_000000000001); message stored:"
                " bellhop send: body longer than 8000 characters; callboard and bellhop may not"
                " match; callboard doctor --reping rings it again once they do"
            ),
        ),
        (
            {
                "raw": json.dumps(
                    {
                        "schema_version": 1,
                        "status": "error",
                        "exit_code": 5,
                        "error": {"code": "hls_unavailable", "message": "hls timed out"},
                    }
                ),
                "exit_code": 5,
            },
            "pending",
            "ring outcome unclear for nanna (cb_000000000001); message stored: bellhop send: hls timed out",
        ),
        (
            {"raw": "not json at all"},
            "pending",
            (
                "ring outcome unclear for nanna (cb_000000000001); message stored:"
                " bellhop send printed no schema_version 1 JSON (exit 0)"
            ),
        ),
        (
            {"raw": '{"schema_version": 1, "status": "ok", "message": {"id": 7}}'},
            "pending",
            (
                "ring outcome unclear for nanna (cb_000000000001); message stored:"
                " bellhop send returned no message"
            ),
        ),
        (
            {"sleep": 3},
            "pending",
            (
                "ring outcome unclear for nanna (cb_000000000001); message stored:"
                " bellhop send timed out after 0.5s; the outcome is unknown;"
                " callboard doctor --reping resolves it while the message is unread"
            ),
        ),
    ],
)
def test_a_failing_bellhop_never_loses_the_message(
    cb: Callboard, bellhop: FakeBellhop, behaviour: Behaviour, state: str, warning: str
) -> None:
    bellhop.behave(**behaviour)
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json", deadline=0.5)
    assert result.code == 0
    assert result.json()["warnings"] == [warning]
    assert result.err == f"callboard: {warning}\n"
    assert rows("SELECT count(*) FROM messages") == [(1,)]
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, state)


def test_a_missing_bellhop_leaves_the_receipt_pending(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", os.defpath)
    result = cb("--as", "enki", "dm", "nanna", "hello")
    assert result == (
        0,
        "sent cb_000000000001 to @nanna\n",
        (
            "callboard: ring not sent for nanna (cb_000000000001); message stored:"
            " bellhop not found on PATH\n"
        ),
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, "pending")


def test_a_rejected_push_records_the_bellhop_message_as_failed(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-push-rejected.json")
    result = cb("--as", "enki", "dm", "nanna", "hello")
    assert result.err == (
        "callboard: ring failed for nanna (cb_000000000001); message stored: bellhop send:"
        " the receiver rejected bh_000000000001: fake rejected\n"
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "failed")


def test_a_now_that_went_out_as_idle_is_delivered_not_held(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-degraded.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--now", "--json")
    assert (result.code, result.err, result.json()["warnings"]) == (0, "", [])
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "sent")


def test_a_ping_bellhop_held_is_kept_and_reported(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("send", "send-held.json")
    result = cb("--as", "enki", "dm", "nanna", "hello")
    assert result.err == (
        "callboard: ring held by bellhop for nanna (cb_000000000001): no usable route for idle\n"
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")


def test_a_mail_hold_is_not_reported_as_held(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("send", "send-held.json")
    result = cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", "s", "x")
    assert (result.code, result.err) == (0, "")


def test_a_confirm_bellhop_could_not_do_is_passed_on_not_failed(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-unconfirmed.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert (result.code, result.json()["warnings"]) == (
        0,
        [
            (
                "ring handed to bellhop (sent) for nanna (cb_000000000001); warning:"
                " cannot confirm: no transcript to read for this session"
            )
        ],
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "sent")


def test_any_other_bellhop_send_warning_is_passed_on(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("send", "send-not-running.json")
    result = cb("--as", "enki", "dm", "nanna", "later", "--json")
    assert (result.code, result.json()["warnings"]) == (
        0,
        [
            (
                "ring handed to bellhop (pending) for nanna (cb_000000000001); warning:"
                " 'nanna' is not running; the message waits (use --wake to start it)"
            )
        ],
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")


def test_unknown_ids_from_a_refresh_are_passed_on(cb: Callboard, bellhop: FakeBellhop) -> None:
    assert cb("--as", "enki", "dm", "nanna", "one").code == 0
    bellhop.replay("status", "status.json")
    inbox = cb("--as", "nanna", "inbox", "--json")
    assert inbox.json()["warnings"] == [
        "refreshing receipts: bellhop status: unknown message id bh_000000000001"
    ]
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")


def test_reping_rings_only_receipts_bellhop_never_accepted(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "rung").code == 0
    bellhop.behave(raw="garbage")
    assert cb("--as", "enki", "dm", "utu", "missed").code == 0
    monkeypatch.delenv("FAKE_BELLHOP_RAW")
    bellhop.replay("send", "send-replayed.json")
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    before = len(bellhop.calls())
    result = cb("doctor", "--reping", "--json")
    assert result.code == 0
    assert result.json()["repinged"] == 1
    sends = [call for call in bellhop.calls()[before:] if call[0] == "send"]
    assert sends == [_send_argv("utu", "idle", "enki", "cb_000000000002:utu")]
    assert _receipt("cb_000000000002", "utu")[:2] == ("bh_000000000001", "sent")
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 0


def test_an_unwritable_store_exits_1_and_never_calls_bellhop(
    cb: Callboard, bellhop: FakeBellhop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_home = tmp_path / "readonly"
    data_home.mkdir(mode=0o500)
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    assert cb("--as", "enki", "dm", "nanna", "hello").code == 1
    assert bellhop.calls() == []


def test_ping_command_from_config_replaces_bellhop(
    cb: Callboard, bellhop: FakeBellhop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper = tmp_path / "wrapper"
    wrapper.write_text(
        f'#!/bin/sh\necho "$@" > {tmp_path / "wrapped"}\nshift 2\nexec bellhop "$@"\n'
    )
    wrapper.chmod(0o755)
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'ping_command = ["{wrapper}", "--profile", "x"]\n')
    assert cb("--as", "enki", "dm", "nanna", "hello").err == ""
    assert (tmp_path / "wrapped").read_text().split()[:3] == ["--profile", "x", "send"]


@pytest.mark.parametrize("value", ["[]", '"bellhop"', "[1]", '[""]'])
def test_an_invalid_ping_command_is_a_config_error_before_storing(
    cb: Callboard, value: str
) -> None:
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f"ping_command = {value}\n")
    result = cb("--as", "enki", "dm", "nanna", "hello")
    assert result.code == 2
    assert "ping_command must be a non-empty list of strings" in result.err
    assert rows("SELECT count(*) FROM messages") == [(0,)]


@pytest.mark.parametrize(
    ("raw", "warning"),
    [
        (
            "garbage",
            "refreshing receipts: bellhop status printed no schema_version 1 JSON (exit 0)",
        ),
        (
            json.dumps(
                {"schema_version": 1, "status": "error", "error": {"message": "store locked"}}
            ),
            "refreshing receipts: bellhop status: store locked",
        ),
    ],
)
def test_a_failed_refresh_is_a_warning(
    cb: Callboard, bellhop: FakeBellhop, raw: str, warning: str
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "one").code == 0
    bellhop.behave(raw=raw)
    result = cb("--as", "nanna", "inbox", "--json")
    assert result.code == 0
    assert result.json()["warnings"] == [warning]
    assert result.json()["conversations"][0]["unread"] == 1
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")


def _confirm_of(bellhop: FakeBellhop) -> float:
    send = next(call for call in bellhop.calls() if call[0] == "send")
    return float(send[send.index("--confirm") + 1])


def test_a_send_that_starts_late_still_gets_its_whole_budget(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("whoami", "whoami.json")
    bellhop.behave(sleep=1.2)
    started = time.monotonic()
    result = cb("dm", "nanna", "hello", "--json", deadline=2.0)
    elapsed = time.monotonic() - started
    assert (result.code, result.json()["warnings"]) == (0, [])
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")
    assert _confirm_of(bellhop) == 0
    assert elapsed < 3.2


def test_confirm_waits_only_for_the_time_left_after_bellhops_budget(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("whoami", "whoami.json")
    bellhop.behave(sleep=1.2)
    result = cb("dm", "nanna", "hello", "--json", deadline=12.0)
    assert (result.code, result.json()["warnings"]) == (0, [])
    assert 0 < _confirm_of(bellhop) <= 12.0 - 10.0 - 1.2


def test_rings_queued_behind_the_parallel_cap_share_the_deadline(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu,niels").code == 0
    seed(("anu", "anu"))
    assert cb("--as", "enki", "group", "add", "ops", "anu").code == 0
    bellhop.behave(sleep=1.1)
    started = time.monotonic()
    result = cb("--as", "enki", "group", "send", "ops", "@nanna @utu @anu", "--json", deadline=2.0)
    elapsed = time.monotonic() - started
    assert result.code == 0
    assert len(result.json()["warnings"]) == 1
    assert elapsed < 3.2


def test_one_status_call_carries_every_refreshable_id(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.keyed_ids()
    assert cb("--as", "enki", "dm", "nanna", "one").code == 0
    assert cb("--as", "utu", "dm", "nanna", "two").code == 0
    ids = sorted(row[0] for row in rows("SELECT bellhop_id FROM receipts"))
    assert len(set(ids)) == 2
    bellhop.replay("status", "status-pending.json")
    assert cb("--as", "nanna", "inbox").code == 0
    assert [call for call in bellhop.calls() if call[0] == "status"] == [["status", *ids, "--json"]]


def test_ping_command_reaches_identity_join_and_doctor(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'ping_command = ["{FAKES / "bellhop"}"]\n')
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path(sys.executable).parent), os.defpath]))
    bellhop.replay("whoami", "whoami.json")
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    assert cb("join", "enki") == (0, "joined as enki (route enki)\n", "")
    assert cb("dm", "nanna", "hello") == (0, "sent cb_000000000001 to @nanna\n", "")
    checks = cb("doctor", "--json").json()["checks"]
    assert checks[2] == {"name": "bellhop", "status": "ok", "detail": str(FAKES / "bellhop")}
    assert checks[3] == {
        "name": "routes",
        "status": "warn",
        "detail": "2 of 3 routes not listed in this snapshot",
    }


def test_output_that_is_not_utf8_is_malformed_not_a_crash(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_BELLHOP_RAW_HEX", b'{"id": "bh_\xff"}'.hex())
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert result.code == 0
    assert result.json()["warnings"] == [
        (
            "ring outcome unclear for nanna (cb_000000000001); message stored:"
            " bellhop send printed output that is not UTF-8"
        )
    ]
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, "pending")


def test_any_failure_after_storing_still_reports_the_message(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> object:
        raise ValueError("unexpected")

    monkeypatch.setattr("callboard.cli.chat.receipts_of", broken)
    payload = cb("--as", "enki", "dm", "nanna", "hello", "--json").json()
    assert (payload["exit_code"], payload["error"]["code"], payload["message"]["id"]) == (
        1,
        "internal_error",
        "cb_000000000001",
    )


def test_a_long_or_multiline_subject_is_one_short_line_in_the_ping(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    subject = 'Plan "v2"\nline two ' + "x" * 9000
    assert cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", subject, "hi").code == 0
    label = 'Plan \\"v2\\"\\nline two ' + "x" * 60 + "…"
    assert bellhop.entries()[0]["stdin"] == (
        f'callboard cb_000000000001 mail "{label}" from enki (2 chars);'
        " read: callboard read cb_000000000001"
    )


def test_storing_the_message_does_not_spend_the_bellhop_deadline(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = send_direct

    def slow(*args: Any, **kwargs: Any) -> Any:
        time.sleep(1.2)
        return real(*args, **kwargs)

    monkeypatch.setattr("callboard.cli.chat.send_direct", slow)
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json", deadline=1.0)
    assert (result.code, result.json()["warnings"]) == (0, [])
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")


def test_a_timeout_kills_the_whole_bellhop_process_group(cb: Callboard, tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild.pid"
    tmp_pidfile = tmp_path / "grandchild.pid.tmp"
    wrapper = tmp_path / "wrapper"
    wrapper.write_text(
        "#!/bin/sh\n/bin/sleep 30 >/dev/null 2>&1 &\n"
        f"echo $! > {shlex.quote(str(tmp_pidfile))} && "
        f"mv {shlex.quote(str(tmp_pidfile))} {shlex.quote(str(pidfile))}\n"
        "wait\n"
    )
    wrapper.chmod(0o755)
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f"ping_command = {json.dumps([str(wrapper)])}\n")
    started = time.monotonic()
    result = cb("--as", "enki", "dm", "nanna", "hello", deadline=3)
    assert (result.code, time.monotonic() - started < 10) == (0, True)
    grandchild = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _alive(grandchild):
        time.sleep(0.05)
    assert not _alive(grandchild)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_reping_counts_only_rings_bellhop_answered(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    bellhop.behave(raw="garbage")
    assert cb("--as", "enki", "dm", "nanna", "missed").code == 0
    result = cb("doctor", "--reping", "--json")
    assert result.json()["repinged"] == 0
    assert result.json()["warnings"] == [
        (
            "ring outcome unclear for nanna (cb_000000000001); message stored:"
            " bellhop send printed no schema_version 1 JSON (exit 0)"
        )
    ]
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, "pending")


@pytest.mark.parametrize(
    ("fixture", "late_state", "expected_state", "read_at"),
    [
        ("send-confirmed.json", "sending", "confirmed", "2026-11-14T09:00:00Z"),
        ("send-wake-failed.json", "sent", "failed", None),
        ("send-sent.json", "failed", "failed", None),
    ],
)
def test_answers_for_the_same_bellhop_message_advance_receipt_state(
    cb: Callboard,
    bellhop: FakeBellhop,
    fixture: str,
    late_state: PingState,
    expected_state: PingState,
    read_at: str | None,
) -> None:
    bellhop.replay("send", fixture)
    assert cb("--as", "enki", "dm", "nanna", "hello").code == 0
    ring = Ring("cb_000000000001", "nanna", SESSION, "idle", "enki", "text")
    late = Rung(
        ring,
        BellhopMessage("bh_000000000001", late_state, "idle", None),
        late_state == "failed",
        (),
    )
    with closing(open_store(store_path(os.environ))) as conn:
        record(conn, [late], "2026-11-14T09:05:00Z")
    assert _receipt("cb_000000000001", "nanna") == (
        "bh_000000000001",
        expected_state,
        read_at,
        1,
    )


@pytest.mark.parametrize(
    ("fixture", "state"), [("send-confirmed.json", "confirmed"), ("send-read.json", "read")]
)
def test_a_late_refusal_never_turns_a_delivered_receipt_failed(
    cb: Callboard, bellhop: FakeBellhop, fixture: str, state: str
) -> None:
    bellhop.replay("send", fixture)
    assert cb("--as", "enki", "dm", "nanna", "hello").code == 0
    ring = Ring("cb_000000000001", "nanna", SESSION, "idle", "enki", "text")
    with closing(open_store(store_path(os.environ))) as conn:
        record(conn, [Rung(ring, None, True, ())], "2026-11-14T09:05:00Z")
    assert _receipt("cb_000000000001", "nanna")[:3] == (
        "bh_000000000001",
        state,
        "2026-11-14T09:00:00Z",
    )


def test_a_stale_refresh_never_moves_a_sent_receipt_back_to_pending(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-sent.json")
    assert cb("--as", "enki", "dm", "nanna", "hello").code == 0
    bellhop.replay("status", "status-pending.json")
    assert cb("--as", "enki", "receipts", "cb_000000000001", "--json").code == 0
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "sent")


BLOCKING_RING_SOURCE = """
import json
import os
import select
import sys

try:
    control = os.open(os.environ["FAKE_RING_CONTROL_FIFO"], os.O_RDONLY | os.O_NONBLOCK)
except OSError:
    sys.exit(0)
stdin = sys.stdin.read()
if delay := float(os.environ.get("FAKE_RING_READY_DELAY", "0")):
    if select.select([control], [], [], delay)[0]:
        sys.exit(0)
payload = (json.dumps({"argv": sys.argv[1:], "stdin": stdin}) + "\\n").encode("utf-8")
try:
    ready = os.open(os.environ["FAKE_RING_READY_FIFO"], os.O_WRONLY | os.O_NONBLOCK)
    os.write(ready, payload)
except OSError:
    sys.exit(0)
select.select([control], [], [], 30.0)
"""


def _assert_ctrl_c_while_ringing_stops_promptly(
    tmp_path: Path, *, ready_delay: float = 0.0, suppress_sigint: bool = False
) -> None:
    wrapper = tmp_path / "blocking-bellhop.py"
    wrapper.write_text(BLOCKING_RING_SOURCE, encoding="utf-8")
    config = config_path(os.environ)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f"ping_command = [{json.dumps(sys.executable)}, {json.dumps(str(wrapper))}]\n",
        encoding="utf-8",
    )
    ready_fifo = tmp_path / "ring-ready.fifo"
    control_fifo = tmp_path / "ring-control.fifo"
    os.mkfifo(ready_fifo)
    os.mkfifo(control_fifo)
    env = dict(os.environ)
    env["FAKE_RING_READY_FIFO"] = str(ready_fifo)
    env["FAKE_RING_CONTROL_FIFO"] = str(control_fifo)
    if ready_delay:
        env["FAKE_RING_READY_DELAY"] = str(ready_delay)
    else:
        env.pop("FAKE_RING_READY_DELAY", None)
    command = interruptible_command(
        [sys.executable, "-m", "callboard", "--as", "enki", "dm", "nanna", "hi"]
    )
    if suppress_sigint:
        command = suppressed_sigint_command(command)
    with ExitStack() as stack:
        control_fd = os.open(control_fifo, os.O_RDWR | os.O_NONBLOCK)
        stack.callback(os.close, control_fd)
        stack.callback(control_fifo.unlink, missing_ok=True)
        ready_r = os.open(ready_fifo, os.O_RDONLY | os.O_NONBLOCK)
        stack.callback(os.close, ready_r)
        ready_w: int | None = os.open(ready_fifo, os.O_WRONLY | os.O_NONBLOCK)
        stack.callback(lambda: os.close(ready_w) if ready_w is not None else None)
        with session_process(command, stdin=subprocess.DEVNULL, env=env) as process:
            raw = read_line_before_exit(ready_r, process, timeout=15.0)
            if ready_w is not None:
                os.close(ready_w)
                ready_w = None
            if not raw.endswith(b"\n"):
                out, err = (
                    process.communicate(timeout=2) if process.poll() is not None else (b"", b"")
                )
                raise AssertionError(
                    f"ring helper did not become ready: raw={raw!r} code={process.returncode}"
                    f" out={out!r} err={err!r}"
                )
            ready = json.loads(raw.decode("utf-8"))
            assert ready["argv"][0] == "send"
            assert "dm from enki: hi" in ready["stdin"]
            assert process.poll() is None
            assert select.select([ready_r], [], [], 0)[0] == []
            interrupted = time.monotonic()
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=10)
            elapsed = time.monotonic() - interrupted
        assert (process.returncode, elapsed < 3) == (130, True)
        assert stdout == b""
        error_text = stderr.decode("utf-8")
        assert error_text.startswith("callboard: stored cb_") and error_text.endswith(
            ", then interrupted\n"
        )
        assert wait_for_eof(ready_r, timeout=2.0)
        assert rows("SELECT ping_state, bellhop_id FROM receipts WHERE recipient = 'nanna'") == [
            ("pending", None)
        ]


def test_ctrl_c_while_ringing_stops_promptly(tmp_path: Path) -> None:
    _assert_ctrl_c_while_ringing_stops_promptly(tmp_path)


def test_ctrl_c_while_ringing_handles_slow_readiness_and_suppressed_sigint(tmp_path: Path) -> None:
    _assert_ctrl_c_while_ringing_stops_promptly(tmp_path, ready_delay=0.15, suppress_sigint=True)


def test_a_kill_refused_for_an_exited_child_still_reports_the_timeout(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(_pid: int, _signal: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr("callboard.bellhop_client.os.killpg", refused)
    bellhop.behave(sleep=1)
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json", deadline=0.3)
    assert result.json()["warnings"] == [
        (
            "ring outcome unclear for nanna (cb_000000000001); message stored:"
            " bellhop send timed out after 0.3s; the outcome is unknown;"
            " callboard doctor --reping resolves it while the message is unread"
        )
    ]


def _read_fifo_line(fd: int, *, timeout: float = 5.0) -> bytes:
    deadline = time.monotonic() + timeout
    line = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"timed out after {timeout}s waiting for FIFO line; partial={bytes(line)!r}"
            )
        ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
        if not ready:
            continue
        try:
            chunk = os.read(fd, 1)
        except BlockingIOError:
            continue
        if not chunk:
            return bytes(line)
        line.extend(chunk)
        if chunk == b"\n":
            return bytes(line)


DESCENDANT_PIPE_HOLDER_SOURCE = """
import os
import select
import stat
import sys

ready_path, control_path = sys.argv[1], sys.argv[2]
if os.fork() == 0:
    os.setsid()
    if os.getsid(0) != os.getpid():
        os._exit(2)
    try:
        control = os.open(control_path, os.O_RDONLY | os.O_NONBLOCK)
        if select.select([control], [], [], 0)[0]:
            os._exit(0)
        ready = os.open(ready_path, os.O_WRONLY | os.O_NONBLOCK)
        os.write(ready, b"ready\\n")
        select.select([control], [], [], 30.0)
        holding_pipes = stat.S_ISFIFO(os.fstat(1).st_mode) and stat.S_ISFIFO(os.fstat(2).st_mode)
        os.write(ready, b"released\\n" if holding_pipes else b"no-pipes\\n")
        os.close(ready)
        os.close(control)
    except OSError:
        pass
    os._exit(0)
try:
    control = os.open(control_path, os.O_RDONLY | os.O_NONBLOCK)
    select.select([control], [], [], 30.0)
    os.close(control)
except OSError:
    pass
"""


def test_a_descendant_holding_the_pipe_cannot_stretch_the_deadline(
    cb: Callboard, tmp_path: Path
) -> None:
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(DESCENDANT_PIPE_HOLDER_SOURCE, encoding="utf-8")
    ready_fifo = tmp_path / "descendant-ready.fifo"
    control_fifo = tmp_path / "descendant-control.fifo"
    os.mkfifo(ready_fifo)
    os.mkfifo(control_fifo)
    config = config_path(os.environ)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f"ping_command = {json.dumps([sys.executable, '-S', str(wrapper), str(ready_fifo), str(control_fifo)])}\n",
        encoding="utf-8",
    )
    with ExitStack() as stack:
        stack.callback(control_fifo.unlink, missing_ok=True)
        stack.callback(ready_fifo.unlink, missing_ok=True)
        ready_r = os.open(ready_fifo, os.O_RDONLY | os.O_NONBLOCK)
        stack.callback(os.close, ready_r)
        ready_w: int | None = os.open(ready_fifo, os.O_WRONLY | os.O_NONBLOCK)
        stack.callback(lambda: os.close(ready_w) if ready_w is not None else None)
        control_fd: int | None = os.open(control_fifo, os.O_RDWR | os.O_NONBLOCK)

        def release_control() -> None:
            nonlocal control_fd
            control_fifo.unlink(missing_ok=True)
            if control_fd is not None:
                fd = control_fd
                control_fd = None
                with suppress(OSError):
                    os.write(fd, b"1")
                os.close(fd)

        stack.callback(release_control)
        started = time.monotonic()
        result = cb("--as", "enki", "dm", "nanna", "hello", deadline=0.5)
        elapsed = time.monotonic() - started
        assert _read_fifo_line(ready_r, timeout=5.0) == b"ready\n"
        if ready_w is not None:
            os.close(ready_w)
            ready_w = None
        assert select.select([ready_r], [], [], 0)[0] == []
        release_control()
        assert _read_fifo_line(ready_r, timeout=5.0) == b"released\n"
        assert wait_for_eof(ready_r, timeout=2.0)
    assert (result.code, elapsed < 5) == (0, True)


def test_ctrl_c_after_storing_still_reports_the_message(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_args: object) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr("callboard.cli.chat.receipts_of", interrupted)
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    payload = result.json()
    assert (result.code, payload["error"], payload["message"]["id"]) == (
        130,
        {"code": "interrupted", "message": "stored cb_000000000001, then interrupted"},
        "cb_000000000001",
    )


@pytest.mark.parametrize(
    ("fixture", "state"),
    [
        ("send-no-route.json", "failed"),
        ("send-target-not-found.json", "failed"),
        ("send-target-ambiguous.json", "failed"),
        ("send-usage.json", "pending"),
        ("send-hls-unavailable.json", "pending"),
    ],
)
def test_bellhops_refusals_fail_and_its_outages_stay_pending(
    cb: Callboard, bellhop: FakeBellhop, fixture: str, state: str
) -> None:
    bellhop.replay("send", fixture)
    result = cb("--as", "enki", "dm", "nanna", "hello")
    assert result.code == 0
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, state)


def test_a_bellhop_config_error_stays_pending_for_reping(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    envelope = {
        "schema_version": 1,
        "status": "error",
        "exit_code": 2,
        "error": {"code": "invalid_config", "message": "config.toml: unknown key 'agentz'"},
    }
    bellhop.behave(raw=json.dumps(envelope), exit_code=2)
    assert cb("--as", "enki", "dm", "nanna", "hello").code == 0
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, "pending")


def test_an_ok_send_whose_message_failed_warns(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("send", "send-expired.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert result.json()["warnings"] == [
        "ring failed for nanna (cb_000000000001); message stored: bellhop send: expired"
    ]
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "failed")


def test_a_routine_unconfirmed_send_stays_quiet(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("send", "send-not-confirmed.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert (result.err, result.json()["warnings"]) == ("", [])
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "sent")


@pytest.mark.parametrize(
    ("fixture", "state", "warning"),
    [
        ("send-interrupted.json", "sending", "interrupted"),
        (
            "send-internal-error.json",
            "sent",
            "internal error: OSError: [Errno 5] Input/output error",
        ),
    ],
)
def test_an_error_after_bellhop_stored_the_ping_records_its_message(
    cb: Callboard, bellhop: FakeBellhop, fixture: str, state: str, warning: str
) -> None:
    bellhop.replay("send", fixture)
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert result.json()["warnings"] == [
        (
            f"ring outcome unclear (bellhop state {state}) for nanna (cb_000000000001);"
            f" message stored: bellhop send: {warning}"
        )
    ]
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", state)
    assert cb("doctor", "--reping", "--json").json().get("repinged") == 0


def test_a_ping_that_wakes_its_recipient_is_pending_and_unread(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-wake.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert (result.code, result.err, result.json()["warnings"]) == (0, "", [])
    assert _receipt("cb_000000000001", "nanna")[:3] == ("bh_000000000001", "pending", None)


def test_that_confirm_does_not_wait_for_a_wake_stays_quiet(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-wake-confirm.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert (result.code, result.err, result.json()["warnings"]) == (0, "", [])
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")


def test_a_woken_inline_ping_is_unread_while_sent_and_read_once_confirmed(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-wake-confirm.json")
    assert cb("--as", "enki", "dm", "nanna", "hello").code == 0
    bellhop.replay("status", "status-woken.json")
    assert cb("--as", "nanna", "inbox", "--json").json()["conversations"][0]["unread"] == 1
    assert _receipt("cb_000000000001", "nanna") == ("bh_000000000001", "sent", None, 1)
    bellhop.replay("status", "status-confirmed.json")
    receipts = cb("--as", "enki", "receipts", "cb_000000000001", "--json").json()["receipts"]
    assert (receipts[0]["ping_state"], receipts[0]["read_at"]) == (
        "confirmed",
        "2026-11-14T09:00:00Z",
    )
    assert cb("--as", "nanna", "inbox", "--json").json()["conversations"] == []


def test_a_wake_that_cannot_start_keeps_the_ping_pending_and_passes_the_warning_on(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-wake-cannot-launch.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert (result.code, result.json()["warnings"]) == (
        0,
        [
            (
                "ring handed to bellhop (pending) for nanna (cb_000000000001); warning:"
                " cannot launch 'enki':"
                " its cwd /no/such/dir is not a directory; the message waits"
            )
        ],
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "pending")


def test_a_wake_after_a_failed_start_records_the_ping_failed_with_its_detail(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("send", "send-wake-failed.json")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert (result.code, result.json()["warnings"]) == (
        0,
        [
            (
                "ring failed for nanna (cb_000000000001); message stored: bellhop send:"
                " cannot wake 'enki': start failed:"
                " stopped at the trust-folder screen; attach with: tmux -S <tmux-socket> attach"
                " -t =enki; run `bellhop launch enki` to retry"
            )
        ],
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_000000000001", "failed")
    assert cb("doctor", "--reping", "--json").json().get("repinged") == 0


@pytest.mark.parametrize(
    ("level", "confirm", "worst"),
    [("idle", 0.0, 20.0), ("now", 5.0, 20.0), ("hold", 5.0, 15.0), ("hold", 0.0, 10.0)],
)
def test_a_ring_that_may_start_its_agent_is_given_bellhops_tmux_time(
    level: str, confirm: float, worst: float
) -> None:
    ring = Ring("cb_000000000001", "nanna", SESSION, level, "enki", "text")
    assert send_worst(ring, confirm) == worst


@pytest.mark.parametrize(
    ("level", "allow_wake", "budget", "expected"),
    [
        ("idle", True, 20.0, (20.0, True)),
        ("now", True, 20.0, (20.0, True)),
        ("hold", True, 20.0, (10.0, False)),
        ("idle", False, 20.0, (10.0, False)),
        ("idle", True, 12.0, (12.0, True)),
    ],
)
def test_ring_one_hands_wake_adjusted_timeout_to_bellhop_run(
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    allow_wake: bool,
    budget: float,
    expected: tuple[float, bool],
) -> None:
    observed: list[tuple[list[str], float]] = []

    def fake_run(
        command: Sequence[str],
        arguments: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None = None,
        cancel: threading.Event | None = None,
    ) -> bellhop_client.Reply:
        del command, env, stdin, cancel
        observed.append((list(arguments), timeout))
        return bellhop_client.Reply(
            0,
            {
                "schema_version": 1,
                "status": "ok",
                "message": {"id": "bh_000000000001", "state": "pending"},
            },
        )

    monkeypatch.setattr(bellhop_client, "run", fake_run)
    ring = Ring("cb_000000000001", "nanna", SESSION, level, "enki", "text", allow_wake=allow_wake)
    caller = bellhop_client.Caller(("bellhop",), {}, deadline=100.0, budget=budget)
    rung = ring_one(ring, caller, now=lambda: 99.0)
    assert rung.bellhop is not None
    assert (rung.bellhop.state, rung.failed, rung.warnings) == ("pending", False, ())
    expected_timeout, expects_wake = expected
    assert len(observed) == 1
    arguments, timeout = observed[0]
    assert ("--wake" in arguments) is expects_wake
    assert timeout == expected_timeout


def test_bellhop_text_in_a_warning_is_escaped_and_cut(cb: Callboard, bellhop: FakeBellhop) -> None:
    message = "x\x1b[2J" + "y" * 1000
    envelope = {
        "schema_version": 1,
        "status": "error",
        "exit_code": 1,
        "error": {"code": "store_error", "message": message},
    }
    bellhop.behave(raw=json.dumps(envelope), exit_code=1)
    warning = cb("--as", "enki", "dm", "nanna", "hello", "--json").json()["warnings"][0]
    shown = "x\\x1b[2J" + "y" * 1000
    assert (
        warning
        == f"ring outcome unclear for nanna (cb_000000000001); message stored: bellhop send: {shown[:299]}…"
    )


@pytest.mark.parametrize(
    ("message", "warnings", "raw", "prefix"),
    [
        (
            {"id": "bh_1", "state": "failed", "detail": "z\x07" + "q" * 1000},
            [],
            "z\x07" + "q" * 1000,
            "ring failed for nanna (cb_000000000001); message stored: bellhop send:",
        ),
        (
            {"id": "bh_1", "state": "sent"},
            ["w\x1b" + "r" * 1000],
            "w\x1b" + "r" * 1000,
            "ring handed to bellhop (sent) for nanna (cb_000000000001); warning:",
        ),
    ],
)
def test_a_detail_or_warning_from_bellhop_is_escaped_and_cut(
    cb: Callboard,
    bellhop: FakeBellhop,
    message: dict[str, object],
    warnings: list[str],
    raw: str,
    prefix: str,
) -> None:
    envelope = {"schema_version": 1, "status": "ok", "warnings": warnings, "message": message}
    bellhop.behave(raw=json.dumps(envelope))
    shown = raw.replace("\x07", "\\x07").replace("\x1b", "\\x1b")
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    assert result.json()["warnings"] == [f"{prefix} {shown[:299]}…"]


KINDS: tuple[ConversationKind, ...] = ("dm", "group", "mail", "topic")
LEVELS: tuple[Attention | None, ...] = (None, "all", "mentions", "mute")
REQUESTS: tuple[Ping, ...] = ("none", "hold", "idle", "now")
CELLS = list(itertools.product(KINDS, LEVELS, REQUESTS, (False, True), (False, True)))


def _attended(cell: tuple[ConversationKind, Attention | None, Ping, bool, bool]) -> Ping:
    kind, level, requested, mentioned, silenced = cell
    return attended(kind, level, requested=requested, mentioned=mentioned, silenced=silenced)


def test_attended_covers_every_cell_of_the_matrix() -> None:
    expected: dict[Attention, dict[bool, dict[Ping, Ping]]] = {
        "all": {
            False: {"none": "none", "hold": "hold", "idle": "idle", "now": "now"},
            True: {"none": "none", "hold": "hold", "idle": "idle", "now": "now"},
        },
        "mentions": {
            False: {"none": "none", "hold": "none", "idle": "none", "now": "now"},
            True: {"none": "none", "hold": "hold", "idle": "idle", "now": "now"},
        },
        "mute": {
            False: {"none": "none", "hold": "none", "idle": "none", "now": "now"},
            True: {"none": "none", "hold": "none", "idle": "none", "now": "now"},
        },
    }
    assert len(CELLS) == 256
    for cell in CELLS:
        kind, level, requested, mentioned, silenced = cell
        effective = level or DEFAULT_ATTENTION[kind]
        want = "none" if silenced else expected[effective][mentioned][requested]
        assert (cell, _attended(cell)) == (cell, want)


@pytest.mark.parametrize("kind", KINDS)
def test_no_stored_level_means_the_kinds_default(kind: ConversationKind) -> None:
    for _, _, requested, mentioned, silenced in CELLS:
        assert _attended((kind, None, requested, mentioned, silenced)) == _attended(
            (kind, DEFAULT_ATTENTION[kind], requested, mentioned, silenced)
        )


def test_default_levels_reproduce_the_pings_from_before_attention() -> None:
    for now, no_ping, tagged in itertools.product((False, True), repeat=3):
        dm = attended("dm", None, requested=ring_level(now=now), mentioned=tagged, silenced=no_ping)
        assert dm == ("none" if no_ping else ring_level(now=now))
        group = attended(
            "group",
            None,
            requested=ring_level(now=now) if tagged else "idle",
            mentioned=tagged,
            silenced=False,
        )
        assert group == (ring_level(now=now) if tagged else "none")
        urgent = now
        mail = attended(
            "mail", None, requested=mail_level(urgent=urgent), mentioned=tagged, silenced=False
        )
        assert mail == mail_level(urgent=urgent)


def test_session_probe_warning_with_confirmed_ring_says_handed_to_bellhop(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    envelope = {
        "schema_version": 1,
        "status": "ok",
        "warnings": ["cannot reach pi sessions: timed out"],
        "message": {"id": "bh_000000000001", "state": "confirmed", "urgency": "idle"},
    }
    bellhop.behave(raw=json.dumps(envelope))
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    expected = (
        "ring handed to bellhop (confirmed) for nanna (cb_000000000001); warning:"
        " cannot reach pi sessions: timed out"
    )
    assert (result.code, result.err, result.json()["warnings"]) == (
        0,
        f"callboard: {expected}\n",
        [expected],
    )
    assert _receipt("cb_000000000001", "nanna") == (
        "bh_000000000001",
        "confirmed",
        "2026-11-14T09:00:00Z",
        1,
    )


def test_failed_ring_with_session_warning_marks_both_as_failed_and_notes_stored_once(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    envelope = {
        "schema_version": 1,
        "status": "error",
        "exit_code": 4,
        "warnings": ["cannot reach pi sessions: timed out"],
        "error": {"code": "no_route", "message": "no usable route"},
    }
    bellhop.behave(raw=json.dumps(envelope), exit_code=4)
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    expected = [
        "ring failed for nanna (cb_000000000001); message stored: bellhop send: no usable route",
        "ring failed for nanna (cb_000000000001); warning: cannot reach pi sessions: timed out",
    ]
    assert result.code == 0
    assert result.json()["warnings"] == expected
    assert result.err == "".join(f"callboard: {line}\n" for line in expected)
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, "failed")


def test_group_send_with_handed_warning_and_failed_ring_distinguishes_both(
    cb: Callboard, tmp_path: Path
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu").code == 0
    script = tmp_path / "bellhop-mixed"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "target = sys.argv[2] if len(sys.argv) > 2 else ''\n"
        "if target == 'sess-nanna':\n"
        "    print(json.dumps({'schema_version': 1, 'status': 'ok',\n"
        "        'warnings': ['cannot reach pi sessions: timed out'],\n"
        "        'message': {'id': 'bh_nanna', 'state': 'confirmed', 'urgency': 'idle'}}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'schema_version': 1, 'status': 'error', 'exit_code': 4,\n"
        "    'error': {'code': 'no_route', 'message': 'no usable route'}}))\n"
        "sys.exit(4)\n"
    )
    script.chmod(0o755)
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'ping_command = ["{script}"]\n')
    result = cb("--as", "enki", "group", "send", "ops", "@nanna @utu hello", "--json")
    assert result.code == 0
    assert result.json()["warnings"] == [
        (
            "ring handed to bellhop (confirmed) for nanna (cb_000000000001); warning:"
            " cannot reach pi sessions: timed out"
        ),
        "ring failed for utu (cb_000000000001); message stored: bellhop send: no usable route",
    ]
    assert _receipt("cb_000000000001", "nanna")[:2] == ("bh_nanna", "confirmed")
    assert _receipt("cb_000000000001", "utu")[:2] == (None, "failed")


def test_oserror_before_and_after_start_distinguish_not_sent_from_unclear(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "no-such-bellhop"
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'ping_command = ["{missing}"]\n')
    before = cb("--as", "enki", "dm", "nanna", "first", "--json")
    assert before.code == 0
    assert before.json()["warnings"][0].startswith(
        "ring not sent for nanna (cb_000000000001); message stored: cannot run bellhop send:"
    )
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, "pending")

    config.write_text(f'ping_command = ["{FAKES / "bellhop"}"]\n')

    def broken_wait(*_args: object, **_kwargs: object) -> tuple[bytes, bytes]:
        raise OSError("broken pipe")

    monkeypatch.setattr("callboard.bellhop_client._wait", broken_wait)
    after = cb("--as", "enki", "dm", "nanna", "second", "--json")
    assert after.code == 0
    assert after.json()["warnings"] == [
        (
            "ring outcome unclear for nanna (cb_000000000002); message stored:"
            " bellhop send failed: broken pipe"
        )
    ]
    assert _receipt("cb_000000000002", "nanna")[:2] == (None, "pending")


def test_deadline_expired_reports_ring_not_sent_and_not_attempted() -> None:
    ring = Ring("cb_000000000001", "nanna", SESSION, "idle", "enki", "text")
    caller = caller_for([str(FAKES / "bellhop")], os.environ, budget=1.0, now=lambda: 10.0)
    rung = ring_one(ring, caller, now=lambda: 12.0)
    assert (rung.failed, rung.attempted, rung.bellhop) == (False, False, None)
    assert rung.warnings == (
        (
            "ring not sent for nanna (cb_000000000001); message stored:"
            " bellhop send: no time left before the deadline"
        ),
    )


def test_bellhop_not_started_reports_ring_not_sent_and_not_attempted(tmp_path: Path) -> None:
    ring = Ring("cb_000000000001", "nanna", SESSION, "idle", "enki", "text")
    missing_path_caller = caller_for(["bellhop"], {"PATH": str(tmp_path)}, budget=5.0)
    from_path = ring_one(ring, missing_path_caller)
    assert (from_path.failed, from_path.attempted, from_path.bellhop) == (False, False, None)
    assert from_path.warnings == (
        "ring not sent for nanna (cb_000000000001); message stored: bellhop not found on PATH",
    )

    missing_exec_caller = caller_for([str(tmp_path / "no-such-bellhop")], {}, budget=5.0)
    from_spawn = ring_one(ring, missing_exec_caller)
    assert (from_spawn.failed, from_spawn.attempted, from_spawn.bellhop) == (False, False, None)
    assert from_spawn.warnings[0].startswith(
        "ring not sent for nanna (cb_000000000001); message stored: cannot run bellhop send:"
    )


def test_malformed_ok_reply_without_message_preserves_non_routine_warnings(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    envelope = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [
            "not confirmed within 5s",
            "cannot reach pi sessions: timed out",
        ],
        "message": {"id": 7},
    }
    bellhop.behave(raw=json.dumps(envelope))
    result = cb("--as", "enki", "dm", "nanna", "hello", "--json")
    expected = [
        (
            "ring outcome unclear for nanna (cb_000000000001); message stored:"
            " bellhop send returned no message"
        ),
        (
            "ring outcome unclear for nanna (cb_000000000001); warning:"
            " cannot reach pi sessions: timed out"
        ),
    ]
    assert result.code == 0
    assert result.json()["warnings"] == expected
    assert result.err == "".join(f"callboard: {line}\n" for line in expected)
    assert _receipt("cb_000000000001", "nanna")[:2] == (None, "pending")


def test_deletion_notice_key_mismatch_still_records_key_mismatch(
    cb: Callboard, bellhop: FakeBellhop, tmp_path: Path
) -> None:
    bellhop.replay("send", "send-confirmed.json")
    assert cb("--as", "enki", "dm", "nanna", "secret").code == 0
    script = tmp_path / "bellhop-delete-mismatch"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if cmd == 'whoami':\n"
        "    print(json.dumps({'schema_version': 1, 'status': 'ok',\n"
        "        'session': {'session_id': 'sess-enki', 'agent': 'enki'}}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'schema_version': 1, 'status': 'ok',\n"
        "    'warnings': [\"key 'delete:cb_000000000001:nanna' is already stored for bh_old\"\n"
        "        ' with another target or text'],\n"
        "    'message': {'id': 'bh_old', 'state': 'pending', 'urgency': 'idle'}}))\n"
    )
    script.chmod(0o755)
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'ping_command = ["{script}"]\n')
    assert cb("delete", "cb_000000000001", "--no-reason").code == 0
    assert rows(
        "SELECT notice, notice_detail, notice_bellhop_id FROM deletion_recipients"
        " WHERE message_id = 'cb_000000000001' AND recipient = 'nanna'"
    ) == [("uncertain", "key_mismatch", None)]

    ring = Ring("delete:cb_000000000001", "nanna", SESSION, "idle", "callboard", "deleted")
    caller = caller_for([str(FAKES / "bellhop")], os.environ, budget=1.0, now=lambda: 10.0)
    rung = ring_one(ring, caller, now=lambda: 12.0)
    assert rung.warnings == (
        (
            "ring not sent for nanna (delete:cb_000000000001):"
            " bellhop send: no time left before the deadline"
        ),
    )
    with closing(open_store(store_path(os.environ))) as conn:
        assert ring_notices(conn, caller, "2026-11-14T09:05:00Z", "cb_000000000001") == (0, [])


OPENCODE_ROUTE = "ses_d3f46b477ffeeADQSrdcZDDo7w"


def _opencode_claim(cb: Callboard, bellhop: FakeBellhop, handle: str, route: str) -> None:
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {"session_id": route, "harness": "opencode", "title": None, "agent": None},
        },
    )
    assert cb("join", handle, "--native-session", route, "--json").code == 0


def _opencode_send_reply(
    route: str,
    *,
    state: str = "confirmed",
    target_kind: str = "session",
    target_id: str | None = None,
    target_harness: str = "opencode",
    target_agent: str | None = None,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "message": {
            "id": "bh_000000000001",
            "key": None,
            "sender": "enki",
            "urgency": "idle",
            "state": state,
            "degraded_from": None,
            "route": "opencode-plugin",
            "detail": None,
            "created_at": "2026-11-14T09:00:00Z",
            "sent_at": "2026-11-14T09:00:00Z",
            "confirmed_at": "2026-11-14T09:00:00Z" if state == "confirmed" else None,
            "target": {
                "kind": target_kind,
                "agent": route if target_kind == "agent" else target_agent,
                "session_id": target_id if target_id is not None else route,
                "harness": target_harness,
                "title": None,
            },
        },
    }


def test_verified_opencode_outbound_dm_uses_session_only_without_wake_or_hold(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _opencode_claim(cb, bellhop, "oc", OPENCODE_ROUTE)
    bellhop.respond("send", _opencode_send_reply(OPENCODE_ROUTE))
    dm_idle = cb("--as", "enki", "dm", "oc", "hello idle", "--json")
    assert dm_idle.code == 0
    msg_idle = dm_idle.json()["message"]["id"]

    dm_now = cb("--as", "enki", "dm", "oc", "hello now", "--now", "--json")
    assert dm_now.code == 0
    msg_now = dm_now.json()["message"]["id"]

    send_calls = [call for call in bellhop.calls() if call[0] == "send"]
    assert send_calls == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "enki",
            "--key",
            f"{msg_idle}:oc",
            "--confirm",
            "5",
            "--json",
            "--",
            OPENCODE_ROUTE,
        ],
        [
            "send",
            "--session-only",
            "--urgency",
            "now",
            "--from",
            "enki",
            "--key",
            f"{msg_now}:oc",
            "--confirm",
            "5",
            "--json",
            "--",
            OPENCODE_ROUTE,
        ],
    ]
    assert _receipt(msg_idle, "oc") == ("bh_000000000001", "confirmed", "2026-11-14T09:00:00Z", 1)


def test_unverified_ses_named_agent_keeps_legacy_send_arguments(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("sesagent", "sesagent"))
    bellhop.replay("send", "send-pending.json")
    res = cb("--as", "enki", "dm", "sesagent", "hello named", "--json")
    assert res.code == 0
    msg_id = res.json()["message"]["id"]
    send_calls = [call for call in bellhop.calls() if call[0] == "send"]
    assert send_calls == [_send_argv("sesagent", "idle", "enki", f"{msg_id}:sesagent")]


def test_opencode_fails_closed_on_old_bellhop_stale_and_mismatched_target(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _opencode_claim(cb, bellhop, "oc", OPENCODE_ROUTE)

    bellhop.replay("send", "send-usage.json")
    old_res = cb("--as", "enki", "dm", "oc", "needs new bellhop", "--json")
    assert old_res.code == 0
    msg_old = old_res.json()["message"]["id"]
    assert len([c for c in bellhop.calls() if c[0] == "send"]) == 1
    assert _receipt(msg_old, "oc") == (None, "pending", None, 1)

    bellhop.respond("send", _opencode_send_reply(OPENCODE_ROUTE))
    reping = cb("doctor", "--reping", "--json")
    assert reping.code == 0 and reping.json()["repinged"] == 1
    assert _receipt(msg_old, "oc") == ("bh_000000000001", "confirmed", "2026-11-14T09:00:00Z", 1)

    bellhop.replay("send", "send-target-not-found.json")
    stale_res = cb("--as", "enki", "dm", "oc", "stale root", "--json")
    assert stale_res.code == 0
    msg_stale = stale_res.json()["message"]["id"]
    assert _receipt(msg_stale, "oc") == (None, "failed", None, 1)
    recovery = cb("admin", "recovery-candidates", "--json")
    assert recovery.code == 0
    assert [c["id"] for c in recovery.json()["candidates"]] == [msg_stale]

    for bad_reply in (
        _opencode_send_reply(OPENCODE_ROUTE, target_kind="agent"),
        _opencode_send_reply(OPENCODE_ROUTE, target_harness="codex"),
        _opencode_send_reply(OPENCODE_ROUTE, target_agent="oc"),
    ):
        bellhop.respond("send", bad_reply)
        mismatch_res = cb("--as", "enki", "dm", "oc", "wrong target", "--json")
        assert mismatch_res.code == 0
        msg_mismatch = mismatch_res.json()["message"]["id"]
        assert _receipt(msg_mismatch, "oc") == (None, "failed", None, 1)


def test_opencode_hold_retains_unread_in_callboard_with_truthful_no_ring_receipt(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _opencode_claim(cb, bellhop, "oc", OPENCODE_ROUTE)
    calls_before = len(bellhop.calls())

    mail_res = cb(
        "--as", "enki", "mail", "send", "--to", "oc", "--subject", "FYI", "mail body", "--json"
    )
    assert mail_res.code == 0
    mail_id = mail_res.json()["message"]["id"]
    assert rows(
        "SELECT ping, ping_state, bellhop_id, inline, read_at FROM receipts WHERE message_id = ?",
        mail_id,
    ) == [("none", None, None, 0, None)]

    assert cb("--as", "oc", "away", "busy", "--json").code == 0
    dm_res = cb("--as", "enki", "dm", "oc", "while away", "--json")
    assert dm_res.code == 0
    dm_id = dm_res.json()["message"]["id"]
    assert rows(
        "SELECT ping, ping_state, bellhop_id, inline, read_at FROM receipts WHERE message_id = ?",
        dm_id,
    ) == [("none", None, None, 0, None)]
    assert [c for c in bellhop.calls()[calls_before:] if c[0] == "send"] == []

    assert cb("doctor", "--reping", "--json").json()["repinged"] == 0
    assert cb("admin", "recovery-candidates", "--json").json()["candidates"] == []

    inbox_res = cb("--as", "oc", "inbox", "--json")
    assert inbox_res.code == 0
    assert {entry["unread"] for entry in inbox_res.json()["conversations"]} == {1}
    assert len(inbox_res.json()["conversations"]) == 2
    read_dm = cb("--as", "oc", "read", "@enki", "--json")
    assert [m["body"] for m in read_dm.json()["messages"]] == ["while away"]

    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000099', 'dm:enki:oc', 'enki', 'raced', '2026-11-14T09:01:00Z')"
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
            " VALUES ('cb_000000000099', 'oc', 'idle', 'pending', 1)"
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000098', 'dm:enki:oc', 'enki', 'prehold', '2026-11-14T09:01:00Z')"
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
            " VALUES ('cb_000000000098', 'oc', 'hold', 'pending', 0)"
        )
        conn.commit()
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 0
    assert rows(
        "SELECT message_id, ping, ping_state, inline FROM receipts"
        " WHERE message_id IN ('cb_000000000098', 'cb_000000000099') ORDER BY message_id"
    ) == [
        ("cb_000000000098", "none", None, 0),
        ("cb_000000000099", "none", None, 0),
    ]

    caller = caller_for([str(FAKES / "bellhop")], os.environ, budget=5.0)
    rung = ring_one(
        Ring("cb_1", "oc", OPENCODE_ROUTE, "hold", "enki", "text", exact_session=True), caller
    )
    assert (rung.failed, rung.attempted, rung.bellhop) == (True, False, None)


def test_opencode_deletion_notice_uses_exact_session_and_skips_muted_or_away(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _opencode_claim(cb, bellhop, "oc", OPENCODE_ROUTE)
    bellhop.respond("send", _opencode_send_reply(OPENCODE_ROUTE))
    first = cb("--as", "enki", "dm", "oc", "delete active", "--json")
    first_id = first.json()["message"]["id"]
    second = cb("--as", "enki", "dm", "oc", "delete away", "--json")
    second_id = second.json()["message"]["id"]
    third = cb("--as", "enki", "dm", "oc", "delete muted", "--json")
    third_id = third.json()["message"]["id"]

    bellhop.replay("whoami", "whoami.json")
    bellhop.respond("send", _opencode_send_reply(OPENCODE_ROUTE))
    calls_before = len(bellhop.calls())
    assert cb("delete", first_id, "--no-reason", "--json").code == 0
    notice_calls = [c for c in bellhop.calls()[calls_before:] if c[0] == "send"]
    assert notice_calls == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "callboard",
            "--key",
            f"delete:{first_id}:oc",
            "--confirm",
            "5",
            "--json",
            "--",
            OPENCODE_ROUTE,
        ]
    ]

    assert cb("--as", "oc", "attention", "@enki", "mute", "--json").code == 0
    calls_before = len(bellhop.calls())
    assert cb("delete", third_id, "--no-reason", "--json").code == 0
    assert [c for c in bellhop.calls()[calls_before:] if c[0] == "send"] == []
    assert rows(
        "SELECT notice, notice_detail FROM deletion_recipients"
        " WHERE message_id = ? AND recipient = 'oc'",
        third_id,
    ) == [("skipped", "hold_unsupported")]

    assert cb("--as", "oc", "attention", "@enki", "all", "--json").code == 0
    assert cb("--as", "oc", "away", "offline", "--json").code == 0
    calls_before = len(bellhop.calls())
    assert cb("delete", second_id, "--no-reason", "--json").code == 0
    assert [c for c in bellhop.calls()[calls_before:] if c[0] == "send"] == []
    assert rows(
        "SELECT notice, notice_detail FROM deletion_recipients"
        " WHERE message_id = ? AND recipient = 'oc'",
        second_id,
    ) == [("skipped", "hold_unsupported")]


def test_opencode_remote_ring_uses_exact_session_and_clears_hold(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _opencode_claim(cb, bellhop, "oc", OPENCODE_ROUTE)
    peer = Peer("laptop", "u", ("127.0.0.1",), 22, Path("/id"), Path("/kh"), allow_wake=True)
    federation = Federation("studio", (peer,))
    with closing(open_store(store_path(os.environ), check_same_thread=False)) as conn:
        pin_machine(conn, "studio")
        conn.execute(
            "INSERT INTO participants (handle, kind, route, created_at, peer)"
            " VALUES ('laptop/alex', 'agent', NULL, '2026-11-14T09:00:00Z', 'laptop')"
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at)"
            " VALUES ('dm:laptop/alex:oc', 'dm', 'laptop/alex', '2026-11-14T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000077', 'dm:laptop/alex:oc', 'laptop/alex', 'remote hi', '2026-11-14T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint, relay_peer)"
            " VALUES ('laptop', 'cb_000000000077', 'cb_000000000077', 'fp1', 'laptop')"
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
            " VALUES ('cb_000000000077', 'oc', 'idle', 'pending', 0)"
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000078', 'dm:laptop/alex:oc', 'laptop/alex', 'remote held', '2026-11-14T09:00:01Z')"
        )
        conn.execute(
            "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint, relay_peer)"
            " VALUES ('laptop', 'cb_000000000078', 'cb_000000000078', 'fp2', 'laptop')"
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
            " VALUES ('cb_000000000078', 'oc', 'hold', 'pending', 0)"
        )
        conn.commit()
        bellhop.respond("send", _opencode_send_reply(OPENCODE_ROUTE))
        calls_before = len(bellhop.calls())
        caller = caller_for([str(FAKES / "bellhop")], os.environ, budget=10.0)
        count, warnings = ring_remote_messages(conn, federation, caller, "2026-11-14T09:00:02Z")
    assert (count, warnings) == (1, [])
    sent = [c for c in bellhop.calls()[calls_before:] if c[0] == "send"]
    assert sent == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "callboard-federation",
            "--key",
            "cb_000000000077:oc",
            "--confirm",
            "0",
            "--json",
            "--",
            OPENCODE_ROUTE,
        ]
    ]
    assert rows(
        "SELECT ping, ping_state FROM receipts WHERE message_id = 'cb_000000000078' AND recipient = 'oc'"
    ) == [("none", None)]


@pytest.mark.parametrize("invitation", [False, True])
def test_exact_session_ring_uses_session_only_without_wake_or_hold(invitation: bool) -> None:
    ring = Ring(
        "ci_000000000001" if invitation else "cb_000000000001",
        "nanna",
        SESSION,
        "idle",
        "enki",
        "text",
        exact_session=True,
        invitation=invitation,
    )
    assert send_arguments(ring, 5.0) == [
        "send",
        "--session-only",
        "--urgency",
        "idle",
        "--from",
        "enki",
        "--key",
        f"{ring.message_id}:nanna",
        "--confirm",
        "5",
        "--json",
        "--",
        SESSION,
    ]
    assert send_worst(ring, 5.0) == 15.0
    assert send_worst(ring, 0.0) == 10.0


def test_exact_session_ordinary_dm_keeps_receipt_storage_and_message_wording(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    assert cb("--as", "enki", "dm", "nanna", "hello", "--no-ping").code == 0
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "UPDATE receipts SET ping = 'idle', inline = 1 WHERE message_id = 'cb_000000000001'"
            " AND recipient = 'nanna'"
        )
        conn.commit()
    bellhop.behave(
        raw=json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "message": {
                    "id": "bh_exact0000001",
                    "state": "confirmed",
                    "urgency": "idle",
                    "target": {
                        "kind": "session",
                        "session_id": SESSION,
                        "harness": "opencode",
                        "agent": None,
                    },
                },
            }
        )
    )
    ring = Ring(
        "cb_000000000001",
        "nanna",
        SESSION,
        "idle",
        "enki",
        "text",
        exact_session=True,
        invitation=False,
    )
    caller = caller_for([str(FAKES / "bellhop")], os.environ, budget=10.0)
    rung = ring_one(ring, caller)
    assert (rung.failed, rung.warnings) == (False, ())
    assert rung.bellhop is not None
    with closing(open_store(store_path(os.environ))) as conn:
        record(conn, [rung], "2026-11-14T09:05:00Z")
    assert _receipt("cb_000000000001", "nanna") == (
        "bh_exact0000001",
        "confirmed",
        "2026-11-14T09:05:00Z",
        1,
    )

    for wrong_target in (
        {"kind": "agent", "agent": "nanna", "session_id": SESSION, "harness": "opencode"},
        {"kind": "session", "session_id": SESSION, "harness": "claude", "agent": None},
        {"kind": "session", "session_id": SESSION, "harness": "opencode", "agent": "oc"},
    ):
        bellhop.behave(
            raw=json.dumps(
                {
                    "schema_version": 1,
                    "status": "ok",
                    "warnings": [],
                    "message": {
                        "id": "bh_wrong0000001",
                        "state": "confirmed",
                        "urgency": "idle",
                        "target": wrong_target,
                    },
                }
            )
        )
        mismatched = ring_one(ring, caller)
        assert (mismatched.failed, mismatched.bellhop) == (True, None)
        assert mismatched.warnings == (
            "ring failed for nanna (cb_000000000001); message stored: bellhop resolved a different target",
        )

    bellhop.behave(
        raw=json.dumps(
            {
                "schema_version": 1,
                "status": "error",
                "exit_code": 3,
                "error": {"code": "target_not_found", "message": "no live session"},
            }
        ),
        exit_code=3,
    )
    failed = ring_one(ring, caller)
    assert (failed.failed, failed.bellhop) == (True, None)
    assert failed.warnings == (
        "ring failed for nanna (cb_000000000001); message stored: bellhop send: no live session",
    )


def test_invitation_exact_session_allows_non_opencode_and_bound_agent_sessions(
    bellhop: FakeBellhop,
) -> None:
    bellhop.behave(
        raw=json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "message": {
                    "id": "bh_invite000001",
                    "state": "confirmed",
                    "urgency": "idle",
                    "target": {
                        "kind": "session",
                        "session_id": SESSION,
                        "harness": "claude",
                        "agent": "enki",
                    },
                },
            }
        )
    )
    ring = Ring(
        "ci_000000000001",
        SESSION,
        SESSION,
        "idle",
        "lead",
        "text",
        exact_session=True,
        invitation=True,
    )
    caller = caller_for([str(FAKES / "bellhop")], os.environ, budget=10.0)
    rung = ring_one(ring, caller)
    assert (rung.failed, rung.warnings) == (False, ())
    assert rung.bellhop is not None and rung.bellhop.id == "bh_invite000001"


@pytest.mark.parametrize(
    ("level", "kwargs", "match"),
    [
        ("idle", {"invitation": True, "exact_session": False}, "require exact_session=True"),
        ("idle", {"invitation": True, "exact_session": True, "remote": True}, "cannot be remote"),
        ("hold", {"invitation": True, "exact_session": True}, "do not support hold"),
    ],
)
def test_invitation_ring_rejects_invalid_combinations(
    level: str, kwargs: Mapping[str, Any], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        Ring("ci_000000000001", SESSION, SESSION, level, "enki", "text", **kwargs)


def test_send_arguments_rejects_exact_session_hold() -> None:
    ring = Ring("cb_000000000001", "nanna", SESSION, "hold", "enki", "text", exact_session=True)
    with pytest.raises(ValueError, match="exact_session rings do not support hold"):
        send_arguments(ring)


def test_overlapping_invitation_refusal_never_clobbers_or_blocks_accepted_ring(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("send", "send-no-route.json")
    first = cb(
        "--as",
        "niels",
        "invite",
        "--session",
        "2e2042a9-937c-4e03-ba25-74b5ba14a58f",
        "hello",
        "--json",
    )
    assert first.code == 0
    identifier = first.json()["invitation"]["id"]
    target = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
    ring = Ring(
        identifier,
        target,
        target,
        "idle",
        "niels",
        "text",
        exact_session=True,
        invitation=True,
    )
    accepted = Rung(ring, BellhopMessage("bh_000000000001", "sent", "idle", None), False, ())
    late_refusal = Rung(ring, None, True, ())
    with closing(open_store(store_path(os.environ))) as conn:
        record(conn, [accepted], "2026-11-14T09:05:00Z")
        record(conn, [late_refusal], "2026-11-14T09:06:00Z")
    assert rows(
        "SELECT bellhop_id, ping_state, effective_ping FROM invitations WHERE id = ?", identifier
    ) == [("bh_000000000001", "sent", "idle")]


NATIVE_SESSION = "11111111-2222-4333-8444-555555555555"
OPENCODE_SESSION = "ses_away1"
PAIRED = Federation("studio", (Peer("laptop", "u", ("127.0.0.1",), 22, Path("/id"), Path("/kh")),))


@pytest.fixture
def paired() -> Iterator[sqlite3.Connection]:
    with closing(open_store(store_path(os.environ), check_same_thread=False)) as conn:
        pin_machine(conn, "studio")
        for handle, route in (("claude", NATIVE_SESSION), ("oc", OPENCODE_SESSION)):
            join_participant(conn, handle, "agent", route, CLOCK, Session(native_route=route))
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'niels', ?)",
            (CLOCK,),
        )
        for handle in ("nanna", "claude", "oc"):
            set_away(conn, Away(handle, "busy", None, CLOCK))
        conn.execute("PRAGMA busy_timeout = 0")
        yield conn


@pytest.fixture
def other_writer(paired: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    with closing(open_store(store_path(os.environ))) as conn:
        yield conn


def _pending_ring(
    conn: sqlite3.Connection,
    number: int,
    recipient: str,
    ping: str = "idle",
    *,
    relay: str | None = None,
) -> str:
    message_id = f"cb_{number:012x}"
    conn.execute(
        "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
        " VALUES (?, 'group:ops', 'niels', 'hi', ?)",
        (message_id, CLOCK),
    )
    if relay is not None:
        conn.execute(
            "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint, relay_peer)"
            " VALUES (?, ?, ?, 'fp', ?)",
            (relay, message_id, message_id, relay),
        )
    conn.execute(
        "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
        " VALUES (?, ?, ?, 'pending', ?)",
        (message_id, recipient, ping, ping != "hold"),
    )
    return message_id


def _sweep(conn: sqlite3.Connection) -> tuple[int, list[str]]:
    caller = caller_for([str(FAKES / "bellhop")], os.environ, budget=10.0)
    return ring_remote_messages(conn, PAIRED, caller, CLOCK)


@pytest.mark.parametrize(
    ("recipient", "ping", "relay", "change"),
    [
        (None, "idle", None, None),
        ("nanna", "idle", None, None),
        ("claude", "hold", None, None),
        ("claude", "hold", "tower", None),
        ("enki", "idle", "tower", None),
        ("nanna", "idle", "tower", "UPDATE receipts SET read_at = '2026-11-14T09:00:00Z'"),
        ("nanna", "idle", "tower", "UPDATE receipts SET bellhop_id = 'bh_1', ping_state = 'sent'"),
        ("nanna", "idle", "tower", "UPDATE away SET ends_at = '2000-01-01T00:00:00Z'"),
    ],
    ids=[
        "no-messages",
        "local-ring",
        "local-hold-for-native-session",
        "remote-hold-for-native-session",
        "recipient-present",
        "already-read",
        "already-submitted",
        "away-ended",
    ],
)
def test_remote_sweep_with_nothing_to_hold_runs_beside_another_writer(
    paired: sqlite3.Connection,
    other_writer: sqlite3.Connection,
    recipient: str | None,
    ping: str,
    relay: str | None,
    change: str | None,
) -> None:
    if recipient is not None:
        _pending_ring(paired, 1, recipient, ping, relay=relay)
    if change is not None:
        paired.execute(change)
    before = rows("SELECT * FROM receipts")
    other_writer.execute("BEGIN IMMEDIATE")
    assert _sweep(paired) == (0, [])
    other_writer.execute("ROLLBACK")
    assert rows("SELECT * FROM receipts") == before


def test_remote_sweep_holds_every_remote_ring_beyond_the_batch_and_configured_peers(
    paired: sqlite3.Connection, bellhop: FakeBellhop
) -> None:
    count = REMOTE_RING_LIMIT + 2
    for number in range(count):
        _pending_ring(paired, number, "nanna", "now" if number % 2 else "idle", relay="tower")
    _pending_ring(paired, count, "oc", relay="tower")
    _pending_ring(paired, count + 1, "enki", relay="tower")
    _pending_ring(paired, count + 2, "nanna")
    assert _sweep(paired) == (0, [])
    assert rows(
        "SELECT recipient, ping, ping_state, inline, count(*) FROM receipts"
        " GROUP BY 1, 2, 3, 4 ORDER BY 1, 2"
    ) == [
        ("enki", "idle", "pending", 1, 1),
        ("nanna", "hold", "pending", 0, count),
        ("nanna", "idle", "pending", 1, 1),
        ("oc", "none", None, 0, 1),
    ]


@pytest.mark.parametrize(
    ("recipient", "ping"), [("nanna", "idle"), ("nanna", "now"), ("oc", "hold")]
)
def test_remote_sweep_reports_a_locked_store_when_it_has_a_ring_to_change(
    paired: sqlite3.Connection, other_writer: sqlite3.Connection, recipient: str, ping: str
) -> None:
    _pending_ring(paired, 1, recipient, ping, relay="tower")
    other_writer.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        _sweep(paired)
    other_writer.execute("ROLLBACK")
    assert rows("SELECT ping, ping_state FROM receipts") == [(ping, "pending")]


def _once_before(
    conn: sqlite3.Connection, statement: str, change: Callable[[], object]
) -> list[str]:
    changed: list[str] = []

    def trace(sql: str) -> None:
        if not changed and sql.startswith(statement):
            changed.append(sql)
            change()

    conn.set_trace_callback(trace)
    return changed


def test_remote_sweep_decides_again_once_it_has_the_lock(
    paired: sqlite3.Connection, other_writer: sqlite3.Connection
) -> None:
    _pending_ring(paired, 1, "nanna", relay="tower")
    _pending_ring(paired, 2, "claude", relay="tower")

    def change() -> None:
        _pending_ring(other_writer, 3, "nanna", relay="tower")
        other_writer.execute("DELETE FROM away WHERE handle = 'claude'")

    changed = _once_before(paired, "BEGIN IMMEDIATE", change)
    assert _sweep(paired) == (0, [])
    assert changed
    assert rows("SELECT recipient, ping FROM receipts ORDER BY message_id") == [
        ("nanna", "hold"),
        ("claude", "idle"),
        ("nanna", "hold"),
    ]


def test_remote_ring_arriving_after_the_sweep_is_held_before_it_is_sent(
    paired: sqlite3.Connection, other_writer: sqlite3.Connection, bellhop: FakeBellhop
) -> None:
    changed = _once_before(
        paired,
        "SELECT r.message_id, r.recipient, p.route FROM receipts",
        lambda: _pending_ring(other_writer, 1, "nanna", relay="laptop"),
    )
    assert _sweep(paired)[0] == 1
    assert changed
    [sent] = [call for call in bellhop.calls() if call[0] == "send"]
    assert sent[sent.index("--urgency") + 1] == "hold"
    assert rows("SELECT ping, inline FROM receipts") == [("hold", 0)]


@pytest.mark.parametrize("recipient", ["nanna", "claude", "oc"])
def test_remote_sweep_checks_do_not_walk_unread_history(
    paired: sqlite3.Connection, recipient: str
) -> None:
    unread = 500
    with write(paired):
        for number in range(unread):
            _pending_ring(paired, number, recipient, relay="tower")
        paired.execute("UPDATE receipts SET ping_state = 'sent', bellhop_id = 'bh_' || message_id")
    steps = itertools.count()
    paired.set_progress_handler(lambda: next(steps) < 0, 1)
    assert not has_remote_away_rings(paired, CLOCK)
    clear_exact_opencode_holds(paired, None)
    paired.set_progress_handler(None, 1)
    assert next(steps) < unread


def test_opencode_holds_are_cleared_among_other_native_sessions_and_within_scope(
    paired: sqlite3.Connection,
) -> None:
    _pending_ring(paired, 1, "claude", "hold")
    first = _pending_ring(paired, 2, "oc", "hold")
    _pending_ring(paired, 3, "oc", "hold")
    clear_exact_opencode_holds(paired, [first])
    query = "SELECT recipient, ping, ping_state FROM receipts ORDER BY message_id"
    kept = ("claude", "hold", "pending")
    assert rows(query) == [kept, ("oc", "none", None), ("oc", "hold", "pending")]
    clear_exact_opencode_holds(paired, None)
    assert rows(query) == [kept, ("oc", "none", None), ("oc", "none", None)]


def test_opencode_hold_stays_when_the_route_changes_before_the_lock(
    paired: sqlite3.Connection, other_writer: sqlite3.Connection
) -> None:
    _pending_ring(paired, 1, "oc", "hold")
    changed = _once_before(
        paired,
        "BEGIN IMMEDIATE",
        lambda: other_writer.execute(
            "UPDATE participants SET route = 'sess-new' WHERE handle = 'oc'"
        ),
    )
    clear_exact_opencode_holds(paired, None)
    assert changed
    assert rows("SELECT ping, ping_state FROM receipts") == [("hold", "pending")]
