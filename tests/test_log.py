import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from callboard.security import ScreenResult
from callboard.trace import read_events, rotate, trace_path, tracer
from helpers import (
    Callboard,
    FakeBellhop,
    seed,
    traced_callboard,
)


def env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"XDG_DATA_HOME": str(tmp_path / "data"), **extra}


def test_an_event_is_one_private_json_line_without_empty_fields(tmp_path: Path) -> None:
    tracer(env(tmp_path))("command", argv=["who"], code=None, text="x" * 400)

    path = trace_path(env(tmp_path))
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert (event["event"], event["argv"]) == ("command", ["who"])
    assert event["text"] == "x" * 300 + "… (400 characters)"
    assert "code" not in event
    assert path.stat().st_mode & 0o777 == 0o600


def test_tracing_can_be_switched_off(tmp_path: Path) -> None:
    tracer(env(tmp_path, CALLBOARD_TRACE="off"))("command")

    assert not trace_path(env(tmp_path)).exists()


def test_a_planted_link_is_not_written_through(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("mine")
    path = trace_path(env(tmp_path))
    path.parent.mkdir(parents=True)
    path.symlink_to(victim)

    tracer(env(tmp_path))("command")

    assert victim.read_text() == "mine"


def test_reading_keeps_the_last_events_that_hold_every_word(tmp_path: Path) -> None:
    emit = tracer(env(tmp_path))
    emit("sent", message="cb_1", sender="enki")
    emit("sent", message="cb_2", sender="enki")
    emit("sent", message="cb_3", sender="nanna")

    found = read_events(env(tmp_path), count=1, words=["sent", "enki"])

    assert [event["message"] for event in found] == ["cb_2"]


def test_failures_are_failed_commands_and_rings_with_warnings(tmp_path: Path) -> None:
    emit = tracer(env(tmp_path))
    emit("command", argv=["who"], exit=0)
    emit("command", argv=["dm"], exit=3, code="unknown_handle", error="no handle nobody")
    emit("sent", message="cb_1", receipts=[])
    emit("sent", message="cb_2", warnings=["nanna was not rung: no_route"])

    found = read_events(env(tmp_path), count=10, failures=True)

    assert [event.get("code") or event.get("message") for event in found] == [
        "unknown_handle",
        "cb_2",
    ]


@pytest.fixture
def traced(capsys: pytest.CaptureFixture[str]) -> Callboard:
    return traced_callboard(capsys, 1)


def events(traced: Callboard, *words: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = traced("log", "-n", "100", "--json", *words).json()["events"]
    return found


def test_prune_preview_does_not_write_a_trace(traced: Callboard) -> None:
    result = traced("prune", "--dry-run")
    assert result == (0, "would prune 0 participants\n", "")
    assert events(traced, "command") == []


@pytest.mark.parametrize(
    "argv",
    [
        ("log", "--bogus"),
        ("log", "-n", "0"),
        ("log", "\udcff"),
        ("--as", "who", "log", "--bogus"),
        ("--", "log", "--bogus"),
        ("prune", "--dry-run", "--bogus"),
        ("prune", "--dry-run=yes"),
        ("--dry-run", "prune"),
        ("--", "prune", "--dry-run", "--bogus"),
        ("autojoin", "--bogus"),
        ("autojoin", "--wait", "x"),
        ("federation", "worker"),
        ("federation", "worker", "--as", "alex"),
        ("federation", "--as", "sync", "worker"),
        ("federation", "receive"),
        ("federation", "service", "--bogus"),
        ("federation", "authorized-key", "peer"),
    ],
)
def test_a_malformed_untraced_command_leaves_no_trace(
    traced: Callboard, argv: tuple[str, ...]
) -> None:
    result = traced(*argv, "--json") if "--" not in argv else traced(*argv)

    assert result.code == 2
    assert not trace_path(os.environ).exists()


@pytest.mark.parametrize(
    "argv",
    [
        ("who", "--bogus"),
        ("who", "log"),
        ("--as", "log", "who", "--bogus"),
        ("--as=a log", "who", "--bogus"),
        ("dm", "nanna", "--bogus", "--", "log"),
        ("-a note", "log"),
        ("-1", "log"),
        ("federation", "-1", "worker"),
        ("--", "--as", "who", "log"),
        ("prune", "--bogus"),
        ("prune", "--", "--dry-run"),
        ("prune", "--as", "--", "--dry-run"),
        ("federation", "sync", "--bogus"),
        ("federation", "bogus", "worker"),
        ("federation", "--as", "worker", "sync", "--bogus"),
        ("--bogus",),
    ],
)
def test_a_malformed_traced_command_leaves_only_its_result(
    traced: Callboard, argv: tuple[str, ...]
) -> None:
    assert traced(*argv).code == 2

    [event] = events(traced, "command")
    assert set(event) - {"argv"} == {"at", "pid", "event", "exit", "code", "ms"}
    assert event.get("argv") in (None, ["dm"])


def test_redaction_commands_do_not_write_or_echo_to_trace(
    traced: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("alice", None), ("bob", None))
    assert traced("--as", "alice", "dm", "bob", "synthetic-canary", "--no-ping").code == 0
    path = trace_path(os.environ)
    before = path.read_bytes()
    calls = (
        ("admin", "redact", "cb_000000000001", "--json"),
        ("admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"),
        ("admin", "redact", "cb_000000000001", "--apply", "--acknowledge-maintenance", "--json"),
        ("admin", "redact", "synthetic-canary", "--apply", "--acknowledge-maintenance", "--json"),
        ("admin", "redact", "cb_000000000001", "--unexpected", "synthetic-canary", "--json"),
    )
    assert [traced(*args).code for args in calls] == [0, 0, 1, 2, 2]
    assert path.read_bytes() == before
    assert b"synthetic-canary" not in path.read_bytes()


def test_only_non_message_commands_leave_their_arguments_and_error_details(
    traced: Callboard,
) -> None:
    seed(("enki", "enki"))

    traced("--as", "enki", "who", "--json")
    traced("--as", "enki", "dm", "nobody", "hello")

    ok, refused = events(traced, "command")
    assert (ok["argv"], ok["exit"]) == (["--as", "enki", "who", "--json"], 0)
    assert (refused["argv"], refused["exit"], refused["code"]) == (["dm"], 3, "unknown_handle")


def test_rejected_and_invalid_sends_trace_only_operation_and_result(
    traced: Callboard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed(("enki", None), ("nanna", None))
    marker = "SyntheticTraceMarker"
    result = ScreenResult("reject", "test/actual-model", 0.95, "instruction_subversion")
    monkeypatch.setattr("callboard.cli.context.screen", lambda *_args: result)
    assert (
        traced(
            "--as",
            "enki",
            "mail",
            "send",
            "--to",
            "nanna",
            "--subject",
            marker,
            "--attach",
            f"/private/{marker}.txt",
            "--json",
            stdin=f"{marker} stdin",
        ).json()["error"]["code"]
        == "screening_rejected"
    )
    assert traced("--as", "enki", "dm", "nanna", "--reply-to", marker, marker).code == 3
    assert traced("dm", "nanna", "--bogus", marker).code == 2
    assert traced(marker, f"{marker} payload").code == 2

    assert marker not in trace_path(os.environ).read_text()
    rejected, invalid, malformed, unknown = events(traced, "command")
    assert [
        (event["argv"], event["exit"], event["code"]) for event in (rejected, invalid, malformed)
    ] == [
        (["mail", "send"], 1, "screening_rejected"),
        (["dm"], 3, "message_not_found"),
        (["dm"], 2, "usage"),
    ]
    assert set(unknown) == {"at", "pid", "event", "exit", "code", "ms"}


@pytest.mark.parametrize(
    "argv",
    [
        ("join", "enki", "--as", "SyntheticTraceMarker"),
        ("federation", "sync", "--as", "SyntheticTraceMarker"),
        ("federation", "--as", "SyntheticTraceMarker", "sync"),
    ],
)
def test_a_refused_as_after_the_command_traces_only_the_result(
    traced: Callboard, argv: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CALLBOARD_AS", "SyntheticTraceMarker")
    assert "does not take --as" in traced(*argv).err

    [event] = events(traced, "command")
    assert set(event) == {"at", "pid", "event", "exit", "code", "ms"}
    assert (event["exit"], event["code"]) == (2, "usage")


def test_sent_trace_records_warning_count_without_bellhop_warning_text(
    traced: Callboard,
    ringing: FakeBellhop,
) -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    marker = "SyntheticEchoedMessage"
    ringing.behave(
        raw=json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [marker],
                "message": {"id": "bh_000000000001", "state": "pending"},
            }
        )
    )
    assert traced("--as", "enki", "dm", "nanna", marker).code == 0
    [event] = traced("log", "--errors", "--json").json()["events"]
    assert (event["event"], event["warning_count"]) == ("sent", 1)
    assert marker not in trace_path(os.environ).read_text()


def test_sent_trace_counts_an_at_here_lookup_warning(
    traced: Callboard,
    ringing: FakeBellhop,
) -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    assert traced("--as", "enki", "group", "create", "crew", "--members", "nanna").code == 0
    ringing.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "error",
            "exit_code": 1,
            "error": {"code": "internal_error", "message": "boom"},
        },
    )
    assert traced("--as", "enki", "group", "send", "crew", "@here hi").code == 0
    [event] = traced("log", "--errors", "--json").json()["events"]
    assert (event["event"], event["warning_count"]) == ("sent", 1)


def test_invitation_trace_records_only_the_operation_and_warning_count(
    traced: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("lead", None))
    bellhop.replay("sessions", "sessions.json")
    marker = "invitation content sample"
    bellhop.respond(
        "send",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [marker],
            "message": {
                "id": "bh_000000000001",
                "state": "confirmed",
                "target": {
                    "kind": "session",
                    "session_id": "2e2042a9-937c-4e03-ba25-74b5ba14a58f",
                },
            },
        },
    )

    sent = traced("invite", "--as", "lead", "--title", "alpha", marker, "--json")

    assert sent.code == 0
    invitation_id = sent.json()["invitation"]["id"]
    [invited, command] = events(traced)
    assert (invited["event"], invited["invitation"], invited["warning_count"]) == (
        "invited",
        invitation_id,
        1,
    )
    assert (command["event"], command["argv"], command["exit"]) == ("command", ["invite"], 0)
    assert marker not in trace_path(os.environ).read_text()


def test_errors_keeps_only_what_went_wrong(traced: Callboard) -> None:
    seed(("enki", "enki"))
    traced("--as", "enki", "who", "--json")
    traced("--as", "enki", "dm", "nobody", "hello")

    found = traced("log", "--errors", "--json").json()["events"]

    assert [(event["event"], event["code"]) for event in found] == [("command", "unknown_handle")]


def test_a_sent_message_leaves_its_receipts(traced: Callboard, ringing: FakeBellhop) -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"))

    sent = traced("--as", "enki", "dm", "nanna", "hello", "--json").json()["message"]

    [event] = events(traced, '"event": "sent"')
    assert (event["message"], event["sender"]) == (sent["id"], "enki")
    assert event["receipts"] == sent["receipts"]


def test_the_log_command_is_not_itself_recorded(traced: Callboard) -> None:
    traced("who")
    events(traced)

    assert [event["argv"] for event in events(traced, "command")] == [["who"]]


def test_the_text_form_is_one_line_per_event(traced: Callboard) -> None:
    traced("who")

    [line] = traced("log").out.splitlines()

    clock, pid, event, *fields = line.split(" ")
    assert (len(clock), pid[0] + pid[-1], event) == (12, "[]", "command")
    assert 'argv=["who"]' in fields


def test_an_empty_trace_says_where_it_looked(traced: Callboard) -> None:
    assert traced("log").out.startswith("no matching events in ")


def test_log_is_not_recorded_behind_a_handle_either(traced: Callboard) -> None:
    seed(("enki", "enki"))
    traced("--as", "enki", "who")

    traced("--as", "enki", "log")

    assert [event["argv"] for event in events(traced, "command")] == [["--as", "enki", "who"]]


def test_a_file_that_cannot_be_set_aside_is_emptied_instead_of_growing(tmp_path: Path) -> None:
    emit = tracer(env(tmp_path))
    emit("first")
    path = trace_path(env(tmp_path))
    path.with_name("trace.jsonl.1").mkdir()

    rotate(path, limit=10)
    emit("second")

    assert [json.loads(line)["event"] for line in path.read_text().splitlines()] == ["second"]


def test_reading_takes_the_end_of_a_long_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emit = tracer(env(tmp_path))
    for number in range(50):
        emit("sent", number=number)
    monkeypatch.setattr("callboard.trace.READ_LIMIT", 300)

    found = read_events(env(tmp_path), count=2)

    assert [event["number"] for event in found] == [48, 49]


def test_a_removed_working_directory_does_not_fail_a_command(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    script = 'rmdir "$PWD" && exec "$0" -m callboard --version'

    done = subprocess.run(
        ["/bin/sh", "-c", script, sys.executable],
        cwd=gone,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert (done.returncode, done.stderr) == (0, "")
    [event] = read_events(os.environ, count=5)
    assert (event["argv"], event.get("cwd")) == (["--version"], None)


def test_search_traces_only_the_operation_and_result(traced: Callboard) -> None:
    seed(("enki", "enki"), ("nanna", None))
    marker = "syntheticsearchmarker"
    assert traced("--as", "nanna", "dm", "enki", f"note {marker}").code == 0
    outcomes = [
        traced("--as", "enki", "search", marker, "--from", f"{marker}x", "--in", f"@{marker}"),
        traced("--as", "enki", "search", marker, "--since", f"{marker}-1"),
        traced("--as", "enki", "search", marker, "--in", f"group:{marker}", "--json"),
        traced("--as", marker, "search", marker),
        traced("--as", "enki", "search", marker, "--bogus", marker),
    ]

    assert [result.code for result in outcomes] == [0, 2, 0, 3, 2]
    assert marker not in trace_path(os.environ).read_text()
    searches = [event for event in events(traced, "command") if event["argv"] == ["search"]]
    assert [(event["exit"], event.get("code")) for event in searches] == [
        (0, None),
        (2, "usage"),
        (0, None),
        (3, "unknown_handle"),
        (2, "usage"),
    ]
    assert {key for event in searches for key in event} == {
        "at",
        "pid",
        "event",
        "argv",
        "exit",
        "code",
        "ms",
    }


def test_group_descriptions_stay_out_of_the_trace(traced: Callboard) -> None:
    seed(("enki", "enki"), ("nanna", None))
    marker = "syntheticdescriptionmarker"
    outcomes = [
        traced("--as", "enki", "group", "create", "ops", "--open", "--description", marker),
        traced("--as", "enki", "group", "describe", "ops", f"{marker} again"),
        traced("--as", "nanna", "group", "describe", "ops", marker),
        traced("--as", "enki", "group", "describe", "ops", marker, "--bogus"),
    ]
    assert [result.code for result in outcomes] == [0, 0, 3, 2]
    assert marker not in trace_path(os.environ).read_text()
    assert marker in traced("--as", "enki", "group", "info", "ops").out
    commands = [event for event in events(traced, "command") if "group" in event["argv"]]
    assert [(event["argv"], event["exit"]) for event in commands] == [
        (["group", "create"], 0),
        (["group", "describe"], 0),
        (["group", "describe"], 3),
        (["group", "describe"], 2),
        (["--as", "enki", "group", "info", "ops"], 0),
    ]


def test_an_away_note_is_traced_as_the_bare_command(traced: Callboard) -> None:
    seed(("nanna", None))
    assert traced("--as", "nanna", "away", "SyntheticAwayMarker", "--for", "1h").code == 0
    assert [event["argv"] for event in events(traced, "command")] == [["away"]]
    assert "SyntheticAwayMarker" not in trace_path(os.environ).read_text()
