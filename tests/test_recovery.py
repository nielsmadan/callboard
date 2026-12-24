import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from callboard.bellhop_client import BellhopTimeout, Reply, caller_for
from callboard.cli.dispatch import run
from callboard.models import STAMP, Runtime
from callboard.paths import config_path, data_dir, store_path
from callboard.recovery import (
    LOOKUP_FAILED,
    LOOKUP_TIMED_OUT,
    NO_OUTCOME,
    NOT_RECHECKED,
    NOT_RETURNED,
    NOTHING_SETTLED,
    OUTCOME_UNKNOWN,
    SCAN_CAP,
    STILL_SENDING,
    STOPPED_EARLY,
    Lookup,
    Position,
    Unread,
    ring_lookup,
    scan,
)
from callboard.store import MIGRATIONS, connect, migrate, open_store, schema_version, write
from helpers import CLOCK, Callboard, FakeBellhop, enable, rows, seed

LONG = "x" * 600
COMMAND = ("admin", "recovery-candidates", "--json")
DAY_BEFORE = "2026-11-13T09:00:00Z"
UNDER_A_DAY_AGO = "2026-11-14T08:00:00Z"
SENTINEL = "content-7f3a"


@pytest.fixture
def people(ringing: FakeBellhop) -> FakeBellhop:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("utu", "sess-utu"), ("niels", None))
    ringing.replay("send", "send-sent.json")
    ringing.keyed_ids()
    return ringing


def dm(
    cb: Callboard,
    text: str = "hi",
    *flags: str,
    to: str = "nanna",
    clock: str = CLOCK,
) -> str:
    result = cb("--as", "enki", "dm", to, text, *flags, clock=clock)
    assert result.code == 0, result.err
    return str(rows("SELECT id FROM messages ORDER BY seq DESC LIMIT 1")[0][0])


def _now() -> str:
    return datetime.now(UTC).strftime(STAMP)


def recover(cb: Callboard, *args: str, clock: str = CLOCK, deadline: float = 20.0) -> Any:
    result = cb("--as", "scheduler", *COMMAND, *args, clock=clock, deadline=deadline)
    assert (result.code, result.err) == (0, "")
    return result.json()


def listed(found: Any) -> list[str]:
    return [item["id"] for item in found["candidates"]]


def bellhop_id(message_id: str) -> str:
    return str(rows("SELECT bellhop_id FROM receipts WHERE message_id = ?", message_id)[0][0])


def status(identifier: str, state: str, detail: str | None = None) -> dict[str, object]:
    return {"id": identifier, "state": state, "detail": detail, "urgency": "idle"}


def answer(bellhop: FakeBellhop, *rings: dict[str, object], warnings: Sequence[str] = ()) -> None:
    bellhop.respond(
        "status",
        {"schema_version": 1, "status": "ok", "warnings": [*warnings], "messages": [*rings]},
    )


def change(statement: str, *params: object) -> None:
    with closing(open_store(store_path(os.environ))) as conn, write(conn):
        conn.execute(statement, params)


def status_calls(bellhop: FakeBellhop) -> list[list[str]]:
    return [call for call in bellhop.calls() if call[0] == "status"]


def configure(source: str) -> None:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_an_unread_direct_message_is_listed_with_exactly_these_fields(
    cb: Callboard, people: FakeBellhop
) -> None:
    message = dm(cb, LONG)
    assert recover(cb) == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "candidates": [
            {
                "id": message,
                "recipient": "nanna",
                "sender": "enki",
                "created_at": CLOCK,
                "away": False,
            }
        ],
        "next_cursor": None,
        "incomplete": False,
        "skipped": [],
    }


def _read(cb: Callboard, message: str) -> None:
    assert cb("--as", "nanna", "read", message).code == 0


def _mute(cb: Callboard, _: str) -> None:
    assert cb("--as", "nanna", "attention", "@enki", "mute").code == 0


def _sql(statement: str) -> Callable[[Callboard, str], None]:
    return lambda _, __: change(statement)


@pytest.mark.parametrize(
    "exclude",
    [
        pytest.param(_read, id="read"),
        pytest.param(_mute, id="muted-since"),
        pytest.param(_sql("UPDATE participants SET kind = 'human' WHERE handle = 'nanna'")),
        pytest.param(
            _sql("UPDATE participants SET pruned_at = created_at WHERE handle = 'nanna'"),
            id="pruned",
        ),
        pytest.param(
            _sql("UPDATE participants SET route = NULL WHERE handle = 'nanna'"), id="no-route"
        ),
        pytest.param(
            _sql("UPDATE conversations SET archived = 1 WHERE id LIKE '%nanna%'"), id="archived"
        ),
        pytest.param(
            _sql("UPDATE conversations SET kind = 'topic' WHERE id LIKE '%nanna%'"), id="topic"
        ),
        pytest.param(
            _sql("UPDATE receipts SET ping = 'hold' WHERE recipient = 'nanna'"), id="held"
        ),
    ],
)
def test_a_listed_message_drops_out_once_a_rule_excludes_it(
    cb: Callboard, people: FakeBellhop, exclude: Callable[[Callboard, str], None]
) -> None:
    message = dm(cb, LONG)
    control = dm(cb, LONG, to="utu")
    assert listed(recover(cb)) == [message, control]
    exclude(cb, message)
    assert listed(recover(cb)) == [control]


@pytest.mark.parametrize("flags", [("--no-ping",), ("--now",)], ids=["no-ping", "muted-now"])
def test_a_direct_message_that_was_not_meant_to_ring_is_left_out(
    cb: Callboard, people: FakeBellhop, flags: tuple[str, ...]
) -> None:
    control = dm(cb, LONG, to="utu")
    if flags == ("--now",):
        _mute(cb, "")
    dm(cb, LONG, *flags)
    assert listed(recover(cb)) == [control]


@pytest.mark.parametrize(
    ("command", "noticed"),
    [(("delete",), []), (("admin", "delete", "--acknowledge-operator"), ["enki"])],
    ids=["by-its-sender", "by-the-operator"],
)
def test_neither_a_deleted_message_nor_its_deletion_notice_is_listed(
    cb: Callboard,
    people: FakeBellhop,
    scorer: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    noticed: list[str],
) -> None:
    people.replay("whoami", "whoami.json")
    assert cb("dm", "nanna", LONG).code == 0
    message = str(rows("SELECT id FROM messages")[0][0])
    control = dm(cb, LONG, to="utu")
    assert listed(recover(cb)) == [message, control]
    monkeypatch.setenv("ADMISSION_SCORE", "0.01")
    enable(scorer)
    result = cb(*command, message, stdin="posted in the wrong conversation")
    assert result.code == 0, result.err
    assert [
        entry["argv"][1] for entry in people.entries() if "was deleted" in entry["stdin"]
    ] == noticed
    found = recover(cb)
    assert (listed(found), found["skipped"]) == ([control], [])


def test_a_now_message_is_listed(cb: Callboard, people: FakeBellhop) -> None:
    message = dm(cb, LONG, "--now")
    assert listed(recover(cb)) == [message]


def test_a_message_held_while_the_recipient_was_away_is_left_out(
    cb: Callboard, people: FakeBellhop
) -> None:
    control = dm(cb, LONG, to="utu")
    assert cb("--as", "nanna", "away", "restarting", "--for", "30m").code == 0
    dm(cb, LONG)
    assert listed(recover(cb)) == [control]


def test_group_mentions_and_urgent_mail_are_left_out(cb: Callboard, people: FakeBellhop) -> None:
    control = dm(cb, LONG, to="utu")
    assert cb("--as", "enki", "group", "create", "release", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "release", f"@nanna {LONG}").code == 0
    assert (
        cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", "s", "--urgent", LONG).code
        == 0
    )
    assert rows("SELECT count(*) FROM receipts WHERE recipient = 'nanna' AND ping = 'idle'") == [
        (2,)
    ]
    assert listed(recover(cb)) == [control]


def test_only_the_last_24_hours_are_listed(cb: Callboard, people: FakeBellhop) -> None:
    dm(cb, LONG, clock="2026-11-13T08:59:59Z")
    edge = dm(cb, LONG, clock=DAY_BEFORE)
    assert listed(recover(cb)) == [edge]


def test_away_says_whether_the_recipient_is_away_now(cb: Callboard, people: FakeBellhop) -> None:
    dm(cb, LONG)
    dm(cb, LONG, to="utu")
    assert cb("--as", "nanna", "away", "restarting", "--for", "30m").code == 0
    assert [item["away"] for item in recover(cb)["candidates"]] == [True, False]
    later = recover(cb, clock="2026-11-14T10:00:00Z")
    assert [item["away"] for item in later["candidates"]] == [False, False]
    assert cb("--as", "utu", "away", "offline").code == 0
    open_ended = recover(cb, clock="2026-11-14T10:00:00Z")
    assert [item["away"] for item in open_ended["candidates"]] == [False, True]


def test_listing_emits_no_command_trace(people: FakeBellhop) -> None:
    events: list[str] = []

    def trace(event: str, /, **fields: object) -> None:
        events.append(event)

    runtime = Runtime(os.environ, lambda: CLOCK, lambda: "token", lambda: "", trace=trace)
    assert run([*COMMAND], runtime) == 0
    assert run([*COMMAND, "--invalid"], runtime) == 2
    assert events == []


def _time_out_every_call(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    limits: list[float] = []

    def timed_out(
        command: Sequence[str],
        arguments: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None = None,
        cancel: threading.Event | None = None,
    ) -> Reply:
        limits.append(timeout)
        raise BellhopTimeout("bellhop status: no answer", code="bellhop_failed")

    monkeypatch.setattr("callboard.bellhop_client.run", timed_out)
    return limits


def test_a_status_call_gets_no_more_than_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    limits = _time_out_every_call(monkeypatch)
    caller = caller_for(["bellhop"], os.environ, 30.0)
    ring_lookup(replace(caller, deadline=time.monotonic() + 5), ["bh_000000000001"])
    assert len(limits) == 1
    assert 0 < limits[0] <= 5
    expired = replace(caller, deadline=time.monotonic() - 1)
    assert ring_lookup(expired, ["bh_000000000002"]) == Lookup(failure=LOOKUP_TIMED_OUT)
    assert len(limits) == 1


@pytest.mark.parametrize(
    ("state", "detail", "warnings", "expected"),
    [
        ("confirmed", None, (), "arrived"),
        ("read", None, (), "arrived"),
        ("sent", "fake accepted", (), "candidate"),
        ("sent", "no reply within 10s", (), "candidate"),
        ("sent", "outcome unknown; start failed: trust", (), OUTCOME_UNKNOWN),
        ("sent", None, ("cannot recheck transcripts: hls",), NOT_RECHECKED),
        ("sent", None, ("cannot start the drainer: no",), "candidate"),
        ("pending", None, (), "candidate"),
        ("pending", None, ("cannot recheck transcripts: hls",), "candidate"),
        ("failed", "session gone", (), "candidate"),
        ("sending", None, (), STILL_SENDING),
        ("lost", None, (), NOT_RETURNED),
    ],
)
def test_an_inline_ring_is_judged_by_what_bellhop_says(
    cb: Callboard,
    people: FakeBellhop,
    state: str,
    detail: str | None,
    warnings: tuple[str, ...],
    expected: str,
) -> None:
    message = dm(cb)
    identifier = bellhop_id(message)
    answer(people, status(identifier, state, detail), warnings=warnings)
    found = recover(cb)
    skipped = expected not in {"candidate", "arrived"}
    assert listed(found) == ([message] if expected == "candidate" else [])
    assert found["skipped"] == (
        [{"id": message, "recipient": "nanna", "reason": expected}] if skipped else []
    )
    assert found["incomplete"] is skipped
    assert status_calls(people) == [["status", identifier, "--json"]]


def test_a_ring_missing_from_a_partial_answer_is_skipped(
    cb: Callboard, people: FakeBellhop
) -> None:
    missing = dm(cb)
    known = dm(cb, to="utu")
    answer(
        people,
        status(bellhop_id(known), "sent"),
        warnings=[f"unknown message id {bellhop_id(missing)}"],
    )
    found = recover(cb)
    assert listed(found) == [known]
    assert found["skipped"] == [{"id": missing, "recipient": "nanna", "reason": NOT_RETURNED}]


@pytest.mark.parametrize(
    "break_bellhop",
    [
        pytest.param(
            lambda bellhop, _: bellhop.respond(
                "status",
                {
                    "schema_version": 1,
                    "status": "error",
                    "error": {"code": "store_error", "message": "locked"},
                },
            ),
            id="error",
        ),
        pytest.param(
            lambda bellhop, _: bellhop.respond("status", {"schema_version": 1, "status": "ok"}),
            id="no-messages",
        ),
        pytest.param(lambda bellhop, _: bellhop.behave(raw="not json"), id="garbage"),
        pytest.param(lambda _, patch: patch.setenv("PATH", os.defpath), id="not-on-path"),
    ],
)
def test_a_failed_status_lookup_skips_the_ring_and_keeps_the_proven_ones(
    cb: Callboard,
    people: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    break_bellhop: Callable[[FakeBellhop, pytest.MonkeyPatch], None],
) -> None:
    unproven = dm(cb)
    proven = dm(cb, LONG, to="utu")
    break_bellhop(people, monkeypatch)
    found = recover(cb)
    assert listed(found) == [proven]
    assert found["skipped"] == [{"id": unproven, "recipient": "nanna", "reason": LOOKUP_FAILED}]
    assert found["incomplete"] is True
    assert found["warnings"] == [f"some rings are unproven: {LOOKUP_FAILED}"]


def test_a_hanging_bellhop_leaves_the_whole_process_inside_five_seconds(
    cb: Callboard, people: FakeBellhop
) -> None:
    unproven = dm(cb, clock=_now())
    proven = dm(cb, LONG, to="utu", clock=_now())
    people.behave(sleep=30)
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "callboard", *COMMAND],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert time.monotonic() - started < 5
    found = json.loads(done.stdout)
    assert listed(found) == [proven]
    assert found["skipped"] == [{"id": unproven, "recipient": "nanna", "reason": LOOKUP_TIMED_OUT}]
    assert found["warnings"] == [f"some rings are unproven: {LOOKUP_TIMED_OUT}"]


@pytest.mark.parametrize(
    ("send", "stored", "expected"),
    [
        pytest.param(
            ("send-target-not-found.json", "hi"), ("failed", None), "candidate", id="refused-inline"
        ),
        pytest.param(
            ("send-usage.json", "hi"), ("pending", None), NO_OUTCOME, id="no-outcome-inline"
        ),
        pytest.param(
            ("send-usage.json", LONG), ("pending", None), "candidate", id="no-outcome-pointer"
        ),
        pytest.param(
            ("send-confirmed.json", LONG),
            ("confirmed", "bh_000000000001"),
            "candidate",
            id="confirmed-pointer",
        ),
    ],
)
def test_a_ring_that_needs_no_lookup_is_judged_from_the_store(
    cb: Callboard,
    people: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    send: tuple[str, str],
    stored: tuple[str, str | None],
    expected: str,
) -> None:
    fixture, text = send
    monkeypatch.delenv("FAKE_BELLHOP_KEYED_IDS")
    people.replay("send", fixture)
    message = dm(cb, text)
    assert rows("SELECT ping_state, bellhop_id FROM receipts") == [stored]
    found = recover(cb)
    assert listed(found) == ([message] if expected == "candidate" else [])
    assert [item["reason"] for item in found["skipped"]] == (
        [] if expected == "candidate" else [expected]
    )
    assert status_calls(people) == []


def test_an_inline_ring_recorded_as_confirmed_is_left_out_without_a_lookup(
    cb: Callboard, people: FakeBellhop
) -> None:
    dm(cb)
    change("UPDATE receipts SET ping_state = 'confirmed'")
    found = recover(cb)
    assert (listed(found), found["skipped"], found["incomplete"]) == ([], [], False)
    assert status_calls(people) == []


def _peer(name: str, *, allow_wake: bool) -> str:
    wake = "allow_wake = true\n" if allow_wake else ""
    return (
        f'[federation]\nmachine = "studio"\n[federation.peers.{name}]\nuser = "u"\n'
        f'addresses = ["{name}.local"]\nport = 22\nidentity_file = "/tmp/disposable-key"\n'
        f'known_hosts_file = "/tmp/disposable-pins"\n{wake}'
    )


@pytest.mark.parametrize(
    ("config", "pinned", "is_listed"),
    [
        pytest.param(_peer("mbp", allow_wake=True), "studio", True, id="may-wake"),
        pytest.param(_peer("mbp", allow_wake=False), "studio", False, id="may-not-wake"),
        pytest.param(_peer("other", allow_wake=True), "studio", False, id="unknown-peer"),
        pytest.param("", "studio", False, id="not-federated"),
        pytest.param(_peer("mbp", allow_wake=True), "laptop", False, id="other-machine"),
    ],
)
def test_a_relayed_message_is_listed_only_when_its_peer_may_wake_agents(
    cb: Callboard, people: FakeBellhop, config: str, pinned: str, is_listed: bool
) -> None:
    message = dm(cb, LONG)
    change(
        "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint, relay_peer)"
        " VALUES ('mbp', 'w', ?, 'f', 'mbp')",
        message,
    )
    change("INSERT INTO meta (key, value) VALUES ('federation_machine', ?)", pinned)
    configure(config)
    assert listed(recover(cb)) == ([message] if is_listed else [])


def test_candidates_come_oldest_first_in_pages_below_one_upper_bound(
    cb: Callboard, people: FakeBellhop
) -> None:
    sent = [dm(cb, LONG, clock=f"2026-11-14T08:00:0{second}Z") for second in (3, 1, 2, 5, 4)]
    ordered = [sent[1], sent[2], sent[0], sent[4], sent[3]]
    first = recover(cb, "--limit", "2")
    assert (listed(first), first["incomplete"], first["warnings"]) == (ordered[:2], True, [])
    dm(cb, LONG)
    second = recover(cb, "--limit", "2", "--cursor", first["next_cursor"])
    assert (listed(second), second["incomplete"]) == (ordered[2:4], True)
    third = recover(cb, "--limit", "2", "--cursor", second["next_cursor"])
    assert (listed(third), third["next_cursor"], third["incomplete"]) == (ordered[4:], None, False)


def test_a_page_that_takes_the_last_row_has_no_next_cursor(
    cb: Callboard, people: FakeBellhop
) -> None:
    dm(cb, LONG)
    found = recover(cb, "--limit", "1")
    assert (found["next_cursor"], found["incomplete"]) == (None, False)


def test_rings_bellhop_has_confirmed_do_not_use_up_the_page(
    cb: Callboard, people: FakeBellhop
) -> None:
    arrived = [dm(cb, clock=UNDER_A_DAY_AGO) for _ in range(60)]
    candidate = dm(cb, LONG, to="utu")
    answer(people, *[status(bellhop_id(message), "confirmed") for message in arrived])
    found = recover(cb, "--limit", "50")
    assert (listed(found), found["skipped"], found["next_cursor"]) == ([candidate], [], None)


def test_the_scan_cap_stops_a_page_and_the_cursor_continues(
    cb: Callboard, people: FakeBellhop
) -> None:
    conversation = str(rows("SELECT conversation_id FROM messages WHERE id = ?", dm(cb))[0][0])
    with closing(open_store(store_path(os.environ))) as conn, write(conn):
        for number in range(SCAN_CAP - 1):
            identifier = f"cb_f{number:011x}"
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
                " VALUES (?, ?, 'enki', 'hi', ?)",
                (identifier, conversation, CLOCK),
            )
            conn.execute(
                "INSERT INTO receipts (message_id, recipient, ping, ping_state, bellhop_id,"
                " inline) VALUES (?, 'nanna', 'idle', 'sent', ?, 1)",
                (identifier, f"bh_f{number:011x}"),
            )
    candidate = dm(cb, LONG, to="utu")
    answer(
        people,
        *[status(str(row[0]), "confirmed") for row in rows("SELECT bellhop_id FROM receipts")],
    )
    first = recover(cb)
    assert (listed(first), first["skipped"], first["incomplete"]) == ([], [], True)
    assert first["warnings"] == [STOPPED_EARLY]
    assert [len(call) - 2 for call in status_calls(people)] == [100] * 5
    assert listed(recover(cb, "--cursor", first["next_cursor"])) == [candidate]


@pytest.mark.parametrize(
    "token",
    [
        "",
        "x",
        "r1.1.2",
        "r2.1.2.2026-11-14T09:00:00Z",
        "r1.a.2.2026-11-14T09:00:00Z",
        f"r1.{'9' * 19}.1.2026-11-14T09:00:00Z",
        "r1.1.1.DROP TABLE",
        "r1.99.0.T",
        "r1.99.0.2026-11-14T",
        "r1.99.0.+",
    ],
)
def test_a_malformed_cursor_is_a_usage_error(cb: Callboard, token: str) -> None:
    result = cb(*COMMAND, "--cursor", token)
    assert result.code == 2
    assert result.json()["error"] == {"code": "usage", "message": "malformed cursor"}


@pytest.mark.parametrize(
    "argv",
    [(*COMMAND, "--limit", "0"), (*COMMAND, "--limit", "501"), COMMAND[:2]],
    ids=["limit-low", "limit-high", "no-json"],
)
def test_bad_arguments_are_usage_errors(cb: Callboard, argv: tuple[str, ...]) -> None:
    assert cb(*argv).code == 2


@pytest.mark.parametrize(
    "argv",
    [
        COMMAND,
        ("--as", "scheduler", *COMMAND),
        (*COMMAND, "--as", "scheduler"),
        ("--as", "nanna", *COMMAND),
    ],
    ids=["without", "unjoined", "after", "joined"],
)
def test_as_is_accepted_and_grants_nothing(
    cb: Callboard, people: FakeBellhop, argv: tuple[str, ...]
) -> None:
    message = dm(cb, LONG)
    before = rows("SELECT * FROM participants ORDER BY handle")
    result = cb(*argv)
    assert (result.code, listed(result.json())) == (0, [message])
    assert rows("SELECT * FROM participants ORDER BY handle") == before


def _data_files() -> dict[str, bytes]:
    return {
        str(path): path.read_bytes()
        for path in sorted(data_dir(os.environ).rglob("*"))
        if path.is_file() and not path.name.endswith(("-wal", "-shm"))
    }


def _dump() -> list[str]:
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        return list(conn.iterdump())


def test_a_run_writes_nothing_and_only_asks_bellhop_for_status(
    cb: Callboard, people: FakeBellhop
) -> None:
    arrived = dm(cb)
    dm(cb, LONG, to="utu")
    answer(people, status(bellhop_id(arrived), "confirmed"))
    before = _data_files(), _dump()
    calls = len(people.calls())
    recover(cb)
    assert (_data_files(), _dump()) == before
    assert people.calls()[calls:] == [["status", bellhop_id(arrived), "--json"]]


def test_no_store_means_no_candidates_and_creates_none(cb: Callboard) -> None:
    assert recover(cb)["candidates"] == []
    assert not data_dir(os.environ).exists()


def test_an_old_store_is_refused_without_being_upgraded(cb: Callboard) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True, mode=0o700)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:17])
    result = cb(*COMMAND)
    assert result.code == 1
    assert result.json()["error"] == {
        "code": "store_unavailable",
        "message": "store schema 17 is too old; recovery-candidates needs 18 and does not"
        " upgrade the store",
    }
    with closing(sqlite3.connect(path)) as conn:
        assert schema_version(conn) == 17


@pytest.mark.parametrize("status_answer", ["ok", "error"])
def test_no_message_content_appears_in_the_output(
    cb: Callboard, people: FakeBellhop, tmp_path: Path, status_answer: str
) -> None:
    attached = tmp_path / f"{SENTINEL}-name.txt"
    attached.write_text(SENTINEL)
    dm(cb, f"{SENTINEL} body", "--attach", str(attached), to="utu")
    inline = dm(cb, f"{SENTINEL} body")
    people.respond(
        "status",
        {
            "schema_version": 1,
            "status": status_answer,
            "warnings": [f"cannot recheck transcripts: {SENTINEL}"],
            "error": {"code": SENTINEL, "message": SENTINEL},
            "messages": [status(bellhop_id(inline), "sent", SENTINEL)],
        },
    )
    result = cb(*COMMAND)
    assert (result.code, len(result.json()["candidates"]), len(result.json()["skipped"])) == (
        0,
        1,
        1,
    )
    assert SENTINEL not in result.out + result.err


def _unreadable_rows(*inline: bool) -> list[Unread]:
    return [
        Unread(
            Position(CLOCK, number),
            f"cb_{number}",
            "nanna",
            "enki",
            away=False,
            inline=is_inline,
            ping_state="sent",
            bellhop_id=f"bh_{number}",
        )
        for number, is_inline in enumerate(inline, start=1)
    ]


def _pages(found: list[Unread], size: int) -> Callable[[Position, int], list[Unread]]:
    return lambda after, _: [row for row in found if row.position.seq > after.seq][:size]


def _answers(*lookups: Lookup) -> Callable[[Sequence[str]], Lookup]:
    remaining = iter(lookups)
    return lambda _: next(remaining)


def _expires_after(batches: int) -> Callable[[], bool]:
    checks = iter(range(batches))
    return lambda: next(checks, None) is None


def test_pages_cut_short_by_timeouts_never_repeat_a_receipt() -> None:
    rows_in_store = _unreadable_rows(False, True, True, False, True, True)
    seen: list[str] = []
    position, positions = Position("", 0), []
    while position.seq < len(rows_in_store):
        found = scan(
            _pages(rows_in_store, 2),
            _answers(*[Lookup(failure=LOOKUP_TIMED_OUT)] * 3),
            lambda: False,
            position,
            50,
        )
        position = found.position
        positions.append(position.seq)
        seen += [item.id for item in found.candidates]
        seen += [item.id for item in found.skipped]
    assert sorted(seen) == [f"cb_{number}" for number in range(1, 7)]
    assert positions == sorted(set(positions))


def test_a_later_lookup_that_times_out_leaves_its_rings_for_the_next_page() -> None:
    found = scan(
        _pages(_unreadable_rows(True, True, False, True, False), 2),
        _answers(Lookup(failure=LOOKUP_FAILED), Lookup(failure=LOOKUP_TIMED_OUT)),
        lambda: False,
        Position("", 0),
        50,
    )
    assert [item.id for item in found.skipped] == ["cb_1", "cb_2"]
    assert [item.id for item in found.candidates] == ["cb_3"]
    assert found.position.seq == 3


def test_a_first_lookup_that_times_out_still_advances_the_page() -> None:
    found = scan(
        _pages(_unreadable_rows(True, False, True), 2),
        _answers(Lookup(failure=LOOKUP_TIMED_OUT)),
        _expires_after(1),
        Position("", 0),
        50,
    )
    assert [item.id for item in found.skipped] == ["cb_1"]
    assert [item.id for item in found.candidates] == ["cb_2"]
    assert found.position.seq == 2


def test_an_expired_deadline_stops_after_the_rows_in_hand() -> None:
    found = scan(
        _pages(_unreadable_rows(False, False, False), 2),
        _answers(),
        _expires_after(1),
        Position("", 0),
        50,
    )
    assert ([item.id for item in found.candidates], found.position.seq) == (["cb_1", "cb_2"], 2)


@pytest.mark.parametrize(("deadline", "longest"), [(20.0, 2.5), (1.0, 1.0)])
def test_the_command_gives_bellhop_at_most_its_own_deadline(
    cb: Callboard,
    people: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    deadline: float,
    longest: float,
) -> None:
    dm(cb)
    limits = _time_out_every_call(monkeypatch)
    found = recover(cb, deadline=deadline)
    assert len(limits) == 1
    assert 0 < limits[0] <= longest
    assert [item["reason"] for item in found["skipped"]] == [LOOKUP_TIMED_OUT]


def test_a_deadline_that_passes_before_anything_is_settled_gives_no_cursor(
    cb: Callboard, people: FakeBellhop
) -> None:
    dm(cb, LONG)
    dm(cb, LONG)
    first = recover(cb, "--limit", "1")
    for args in ((), ("--cursor", first["next_cursor"])):
        found = recover(cb, *args, deadline=0.0)
        assert (found["candidates"], found["skipped"]) == ([], [])
        assert (found["next_cursor"], found["incomplete"]) == (None, True)
        assert found["warnings"] == [NOTHING_SETTLED]


def test_next_cursor_is_present_and_null_when_there_is_nothing_to_list(cb: Callboard) -> None:
    result = cb(*COMMAND)
    assert result.out.count("\n") == 1
    found = json.loads(result.out)
    assert (found["next_cursor"], found["incomplete"]) == (None, False)


def test_following_the_cursor_never_repeats_a_cursor_or_a_message(
    cb: Callboard, people: FakeBellhop
) -> None:
    sent = [dm(cb, LONG) if number % 2 else dm(cb) for number in range(7)]
    answer(people)
    seen: list[str] = []
    cursors: list[str] = []
    found = recover(cb, "--limit", "1")
    while True:
        seen += [item["id"] for item in (*found["candidates"], *found["skipped"])]
        if found["next_cursor"] is None:
            break
        cursors.append(found["next_cursor"])
        found = recover(cb, "--limit", "1", "--cursor", found["next_cursor"])
    assert sorted(seen) == sorted(sent)
    assert len(cursors) == len(set(cursors))
