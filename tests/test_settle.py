import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard import ping
from callboard.bellhop_client import SETTLED_DETAIL, Caller, Reply, arrival, call, parse_message
from callboard.models import WaitingRing, quiet
from callboard.paths import store_path
from callboard.receipts import mark_read
from callboard.store import mark_invitation_read, open_store, write
from callboard.trace import read_events
from helpers import (
    CLOCK,
    Callboard,
    FakeBellhop,
    enable,
    lose_outcome,
    rows,
    seed,
    send,
    traced_callboard,
)

ALPHA = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
LONG = "x" * 600
FIRST = "cb_000000000001"
DM_LINE = f"{FIRST}  {CLOCK}  enki: hi\n"
REASON = "posted in the wrong conversation"


@pytest.fixture
def people(ringing: FakeBellhop) -> FakeBellhop:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("utu", "sess-utu"), ("sam", None))
    ringing.keyed_ids()
    ringing.replay("whoami", "whoami.json")
    return ringing


def load_contract(name: str) -> dict[str, Any]:
    path = Path(__file__).parent / "contract" / name
    found: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return found


def ring_id(message_id: str, recipient: str = "nanna") -> str:
    return "bh_" + hashlib.sha256(f"{message_id}:{recipient}".encode()).hexdigest()[:12]


def answered(
    identifier: str,
    state: str = "read",
    detail: str | None = SETTLED_DETAIL,
    urgency: str = "idle",
) -> dict[str, object]:
    return {"id": identifier, "state": state, "detail": detail, "urgency": urgency}


def answer(bellhop: FakeBellhop, command: str, *messages: dict[str, object]) -> None:
    bellhop.respond(
        command,
        {"schema_version": 1, "status": "ok", "warnings": [], "messages": [*messages]},
    )


def settles(bellhop: FakeBellhop, *identifiers: str) -> None:
    answer(bellhop, "settle", *(answered(identifier) for identifier in identifiers))


def settle_calls(bellhop: FakeBellhop) -> list[list[str]]:
    return [call for call in bellhop.calls() if call[0] == "settle"]


def state(message_id: str, recipient: str = "nanna") -> tuple[Any, ...]:
    [found] = rows(
        "SELECT ping_state, read_at, bellhop_id FROM receipts"
        " WHERE message_id = ? AND recipient = ?",
        message_id,
        recipient,
    )
    return found


@pytest.fixture
def traced(capsys: pytest.CaptureFixture[str]) -> Callboard:
    return traced_callboard(capsys, 100)


def settle_events() -> list[dict[str, object]]:
    events = read_events(os.environ, count=100, words=[], failures=False)
    return [event for event in events if event["event"] == "settle"]


def direct(cb: Callboard) -> tuple[str, tuple[str, ...]]:
    return send(cb, "dm", "nanna", "hi"), ("read", "@enki")


def single(cb: Callboard) -> tuple[str, tuple[str, ...]]:
    message_id = send(cb, "dm", "nanna", "hi")
    return message_id, ("read", message_id)


def grouped(cb: Callboard) -> tuple[str, tuple[str, ...]]:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    return send(cb, "group", "send", "ops", "@nanna hi"), ("read", "group:ops")


def threaded(cb: Callboard) -> tuple[str, tuple[str, ...]]:
    root = send(cb, "dm", "nanna", "root", "--no-ping")
    reply = send(cb, "dm", "nanna", "reply", "--reply-to", root)
    return reply, ("thread", root)


@pytest.mark.parametrize("prepare", [direct, single, grouped, threaded])
def test_each_reading_command_settles_the_waiting_ring_of_what_it_read(
    cb: Callboard,
    people: FakeBellhop,
    prepare: Callable[[Callboard], tuple[str, tuple[str, ...]]],
) -> None:
    message_id, command = prepare(cb)
    settles(people, ring_id(message_id))
    result = cb("--as", "nanna", *command)
    assert (result.code, result.err) == (0, "")
    assert settle_calls(people) == [["settle", ring_id(message_id), "--json"]]
    assert state(message_id) == ("read", CLOCK, ring_id(message_id))


def test_one_call_settles_every_ring_the_read_covered(cb: Callboard, people: FakeBellhop) -> None:
    first = send(cb, "dm", "nanna", "one")
    second = send(cb, "dm", "nanna", "two")
    settles(people, ring_id(first), ring_id(second))
    assert cb("--as", "nanna", "read", "@enki").code == 0
    [called] = settle_calls(people)
    assert sorted(called[1:-1]) == sorted([ring_id(first), ring_id(second)])
    assert (state(first)[0], state(second)[0]) == ("read", "read")


def test_reading_as_one_recipient_leaves_the_ring_of_another(
    cb: Callboard, people: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu").code == 0
    message_id = send(cb, "group", "send", "ops", "@nanna @utu hi")
    settles(people, ring_id(message_id))
    assert cb("--as", "nanna", "read", "group:ops").code == 0
    assert settle_calls(people) == [["settle", ring_id(message_id), "--json"]]
    assert state(message_id, "utu") == ("pending", None, ring_id(message_id, "utu"))


@pytest.mark.parametrize(
    ("sent", "settled"),
    [
        ("send-pending.json", True),
        ("send-sending.json", True),
        ("send-sent.json", False),
        ("send-confirmed.json", False),
        ("send-expired.json", False),
    ],
)
def test_only_a_ring_that_can_still_be_waiting_is_settled(
    cb: Callboard, people: FakeBellhop, sent: str, settled: bool
) -> None:
    people.replay("send", sent)
    message_id = send(cb, "dm", "nanna", LONG)
    settles(people, ring_id(message_id))
    assert cb("--as", "nanna", "read", "@enki").code == 0
    assert len(settle_calls(people)) == int(settled)


def test_a_held_ring_is_settled(cb: Callboard, people: FakeBellhop) -> None:
    assert cb("--as", "nanna", "away").code == 0
    people.replay("send", "send-held.json")
    message_id = send(cb, "dm", "nanna", "hi")
    settles(people, ring_id(message_id))
    assert cb("--as", "nanna", "read", "@enki").code == 0
    assert settle_calls(people) == [["settle", ring_id(message_id), "--json"]]


def test_looking_without_marking_settles_nothing(cb: Callboard, people: FakeBellhop) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    for command in (
        ("read", "@enki", "--peek"),
        ("read", message_id, "--peek"),
        ("thread", message_id, "--peek"),
        ("history", "@enki"),
        ("search", "hi"),
    ):
        assert cb("--as", "nanna", *command).code == 0
    assert settle_calls(people) == []
    assert state(message_id) == ("pending", None, ring_id(message_id))


def test_nothing_waiting_costs_no_call(cb: Callboard, people: FakeBellhop) -> None:
    send(cb, "dm", "nanna", "quiet", "--no-ping")
    assert cb("--as", "nanna", "read", "@enki").code == 0
    assert cb("--as", "nanna", "read", "@enki").code == 0
    assert settle_calls(people) == []
    ringed = send(cb, "dm", "nanna", "hi")
    settles(people, ring_id(ringed))
    assert cb("--as", "nanna", "read", "@enki").code == 0
    assert cb("--as", "nanna", "thread", ringed).code == 0
    assert len(settle_calls(people)) == 1


def older_bellhop(bellhop: FakeBellhop) -> None:
    message = "argument COMMAND: invalid choice: 'settle'"
    bellhop.respond(
        "settle",
        {
            "schema_version": 1,
            "status": "error",
            "exit_code": 2,
            "error": {"code": "usage", "message": message},
        },
    )


def test_an_older_bellhop_is_not_recorded_as_a_failure(
    cb: Callboard, traced: Callboard, people: FakeBellhop
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    older_bellhop(people)
    assert traced("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")
    assert state(message_id) == ("pending", CLOCK, ring_id(message_id))
    [event] = settle_events()
    assert (event["unsupported"], event.get("error")) == (True, None)
    failures = read_events(os.environ, count=100, words=[], failures=True)
    assert [item["event"] for item in failures] == []


@pytest.mark.parametrize(
    ("break_settle", "error"),
    [
        (
            lambda bellhop: bellhop.respond("settle", {"schema_version": 1, "status": "ok"}),
            "bellhop settle returned no messages",
        ),
        (
            lambda bellhop: bellhop.respond("settle", {"status": "nonsense"}),
            "bellhop settle printed no schema_version 1 JSON",
        ),
        (lambda bellhop: None, "bellhop settle printed no schema_version 1 JSON"),
        (
            lambda bellhop: bellhop.behave(raw="[" * 100_000),
            "bellhop settle printed no schema_version 1 JSON",
        ),
        (
            lambda bellhop: bellhop.behave(raw='{"schema_version": ' + "1" * 5000 + "}"),
            "bellhop settle printed no schema_version 1 JSON",
        ),
    ],
    ids=["no-messages", "not-contract", "crash", "too-deep", "huge-number"],
)
def test_a_settle_that_fails_leaves_the_read_as_it_was(
    cb: Callboard,
    traced: Callboard,
    people: FakeBellhop,
    break_settle: Callable[[FakeBellhop], None],
    error: str,
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    break_settle(people)
    assert traced("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")
    assert state(message_id) == ("pending", CLOCK, ring_id(message_id))
    [event] = settle_events()
    assert event["messages"] == [message_id]
    assert str(event["error"]).startswith(error)


def test_a_missing_bellhop_leaves_the_read_as_it_was(
    cb: Callboard, traced: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", "hi")
    monkeypatch.setenv("PATH", os.defpath)
    assert traced("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")
    assert settle_events()[0]["error"] == "bellhop not found on PATH"


def test_a_store_that_refuses_the_answer_leaves_the_read_as_it_was(
    cb: Callboard, traced: Callboard, people: FakeBellhop
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    settles(people, ring_id(message_id))
    with closing(open_store(store_path(os.environ))) as conn, write(conn):
        conn.execute(
            "CREATE TRIGGER refuse BEFORE UPDATE OF ping_state ON receipts"
            " BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    assert traced("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")
    assert settle_events()[0]["error"] == "refused"


def test_a_hung_settle_is_cut_off(
    cb: Callboard, traced: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", "hi")
    monkeypatch.setattr(ping, "SETTLE_SECONDS", 0.3)
    people.behave(sleep=60)
    assert traced("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")
    assert settle_events()[0]["error"] == "bellhop settle timed out after 0.3s"


def test_the_text_is_out_before_bellhop_answers(cb: Callboard, people: FakeBellhop) -> None:
    send(cb, "dm", "nanna", "hi")
    people.behave(sleep=30)
    with subprocess.Popen(
        [sys.executable, "-m", "callboard", "--as", "nanna", "read", "@enki"],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdout is not None
        assert process.stdout.readline() == DM_LINE
        assert settle_events() == []
        assert process.wait(timeout=30) == 0
    assert len(settle_events()) == 1


def invite(cb: Callboard, bellhop: FakeBellhop) -> str:
    bellhop.replay("sessions", "sessions.json")
    seed(("lead", None))
    result = cb("invite", "--as", "lead", "--session", ALPHA, "--json", stdin="join us")
    assert result.code == 0, result
    identifier: str = result.json()["invitation"]["id"]
    bellhop.replay("whoami", "whoami.json")
    return identifier


def invitation(identifier: str) -> tuple[Any, ...]:
    [found] = rows("SELECT ping_state, read_at FROM invitations WHERE id = ?", identifier)
    return found


def test_reading_an_invitation_settles_its_ring(cb: Callboard, ringing: FakeBellhop) -> None:
    ringing.replay("send", "send-held.json")
    identifier = invite(cb, ringing)
    settles(ringing, "bh_000000000001")
    assert cb("read", identifier, "--peek").code == 0
    assert settle_calls(ringing) == []
    assert cb("read", identifier).code == 0
    assert cb("read", identifier).code == 0
    assert settle_calls(ringing) == [["settle", "bh_000000000001", "--json"]]
    assert invitation(identifier) == ("read", CLOCK)


def sends(bellhop: FakeBellhop) -> list[str]:
    return [call[call.index("--key") + 1] for call in bellhop.calls() if call[0] == "send"]


def test_an_unsent_ring_for_a_read_message_is_never_sent(
    cb: Callboard, people: FakeBellhop
) -> None:
    lose_outcome(people)
    read = send(cb, "dm", "nanna", "hi")
    unread = send(cb, "dm", "utu", "hi")
    assert cb("--as", "nanna", "read", "@enki").code == 0
    people.replay("send", "send-pending.json")
    assert cb("doctor", "--reping").code in {0, 1}
    assert sends(people) == [f"{read}:nanna", f"{unread}:utu", f"{unread}:utu"]
    assert state(read) == ("pending", CLOCK, None)


def test_an_unsent_ring_for_a_read_invitation_is_never_sent(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    lose_outcome(ringing)
    identifier = invite(cb, ringing)
    assert cb("read", identifier).code == 0
    ringing.replay("send", "send-held.json")
    assert cb("doctor", "--reping").code in {0, 1}
    assert sends(ringing) == [f"{identifier}:{ALPHA}"]


def read_during_send(monkeypatch: pytest.MonkeyPatch, mark: Callable[[str, str], None]) -> None:
    ring_one = ping.ring_one

    def reading_first(ring: ping.Ring, *args: Any, **kwargs: Any) -> ping.Rung:
        rung = ring_one(ring, *args, **kwargs)
        mark(ring.message_id, ring.recipient)
        return rung

    monkeypatch.setattr(ping, "ring_one", reading_first)


def test_a_message_read_while_its_ring_was_being_sent_is_settled_by_the_sender(
    cb: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mark(message_id: str, recipient: str) -> None:
        with closing(open_store(store_path(os.environ))) as conn, write(conn):
            mark_read(conn, [message_id], recipient, CLOCK)

    read_during_send(monkeypatch, mark)
    settles(people, ring_id(FIRST))
    message_id = send(cb, "dm", "nanna", "hi")
    assert settle_calls(people) == [["settle", ring_id(message_id), "--json"]]
    assert state(message_id) == ("read", CLOCK, ring_id(message_id))


def test_an_invitation_read_while_being_sent_is_settled_by_the_sender(
    cb: Callboard, ringing: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mark(identifier: str, _: str) -> None:
        with closing(open_store(store_path(os.environ))) as conn:
            mark_invitation_read(conn, identifier, CLOCK)

    read_during_send(monkeypatch, mark)
    ringing.replay("send", "send-held.json")
    settles(ringing, "bh_000000000001")
    identifier = invite(cb, ringing)
    assert settle_calls(ringing) == [["settle", "bh_000000000001", "--json"]]
    assert invitation(identifier) == ("read", CLOCK)


def test_an_unread_message_is_not_settled_by_the_sender(cb: Callboard, people: FakeBellhop) -> None:
    send(cb, "dm", "nanna", "hi")
    assert settle_calls(people) == []


@pytest.fixture
def deletable(people: FakeBellhop, scorer: Path, monkeypatch: pytest.MonkeyPatch) -> FakeBellhop:
    monkeypatch.setenv("ADMISSION_SCORE", "0.01")
    enable(scorer)
    return people


def delete(cb: Callboard, message_id: str) -> None:
    assert cb("delete", message_id, "--json", stdin=REASON).code == 0


def evidence(cb: Callboard, message_id: str) -> tuple[str, str]:
    result = cb("admin", "deletion", message_id, "--json")
    assert result.code == 0, result
    found = {item["recipient"]: item for item in result.json()["deletion"]["recipients"]}
    return found["nanna"]["evidence"], found["nanna"]["detail"]


def test_a_message_read_then_deleted_was_read(cb: Callboard, deletable: FakeBellhop) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    settles(deletable, ring_id(message_id))
    assert cb("--as", "nanna", "read", message_id).code == 0
    delete(cb, message_id)
    assert evidence(cb, message_id) == ("known", "read")


@pytest.mark.parametrize(
    "answers",
    [
        {},
        {"detail": "a wording callboard does not know"},
        {"urgency": "hold"},
    ],
    ids=["settled", "unknown-detail", "settled-hold"],
)
def test_reading_a_deletion_never_shows_that_its_text_arrived(
    cb: Callboard, deletable: FakeBellhop, answers: dict[str, Any]
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    delete(cb, message_id)
    found = answered(ring_id(message_id), **answers)
    answer(deletable, "settle", found)
    answer(deletable, "status", found)
    assert cb("--as", "nanna", "read", message_id).code == 0
    assert settle_calls(deletable) == [["settle", ring_id(message_id), "--json"]]
    assert state(message_id)[0] == "pending"
    assert cb("--as", "enki", "receipts", message_id).code == 0
    assert cb("doctor", "--reping").code in {0, 1}
    assert evidence(cb, message_id) == ("uncertain", "ring_unsettled")


@pytest.mark.parametrize("command", ["settle", "status"])
def test_a_late_confirmation_still_shows_that_the_text_arrived(
    cb: Callboard, deletable: FakeBellhop, command: str
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    delete(cb, message_id)
    confirmed = answered(ring_id(message_id), "confirmed", "fake accepted")
    if command == "settle":
        answer(deletable, "settle", confirmed)
        assert cb("--as", "nanna", "read", message_id).code == 0
    else:
        answer(deletable, "status", confirmed)
        assert cb("--as", "enki", "receipts", message_id).code == 0
    assert evidence(cb, message_id) == ("known", "inline_ring_late")


@pytest.mark.parametrize("command", [("inbox",), ("receipts", FIRST)])
def test_a_ring_settled_elsewhere_does_not_mark_an_unread_message_read(
    cb: Callboard, deletable: FakeBellhop, command: tuple[str, ...]
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    answer(deletable, "status", answered(ring_id(message_id)))
    assert cb("--as", "nanna", *command).code == 0
    assert state(message_id) == ("pending", None, ring_id(message_id))
    delete(cb, message_id)
    assert evidence(cb, message_id) == ("uncertain", "ring_unsettled")


def test_a_replayed_send_of_a_settled_ring_keeps_the_message_unread(
    cb: Callboard, people: FakeBellhop
) -> None:
    lose_outcome(people)
    message_id = send(cb, "dm", "nanna", "hi")
    replayed = {**answered("bh_0000000000aa"), "key": f"{message_id}:nanna"}
    people.respond(
        "send", {"schema_version": 1, "status": "ok", "warnings": [], "message": replayed}
    )
    people.keyed_ids()
    assert cb("doctor", "--reping").code in {0, 1}
    assert state(message_id) == ("pending", None, ring_id(message_id))


def test_a_hold_taken_from_the_inbox_still_counts_as_arrived(
    cb: Callboard, people: FakeBellhop
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    answer(people, "status", answered(ring_id(message_id), "read", None, "hold"))
    assert cb("--as", "enki", "receipts", message_id).code == 0
    assert state(message_id) == ("read", CLOCK, ring_id(message_id))


@pytest.mark.parametrize(
    ("answers", "candidate", "reason"),
    [
        ({}, True, None),
        ({"detail": "unheard of"}, False, "bellhop does not say how the ring was read"),
        ({"detail": None, "urgency": "hold"}, False, None),
    ],
    ids=["settled", "unclear", "taken"],
)
def test_recovery_candidates_go_by_whether_the_text_arrived(
    cb: Callboard,
    people: FakeBellhop,
    answers: dict[str, Any],
    candidate: bool,
    reason: str | None,
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    answer(people, "status", answered(ring_id(message_id), **answers))
    found = cb("--as", "scheduler", "admin", "recovery-candidates", "--json").json()
    assert [item["id"] for item in found["candidates"]] == ([message_id] if candidate else [])
    assert [item["reason"] for item in found["skipped"]] == ([] if reason is None else [reason])


@pytest.mark.parametrize(
    "value",
    [
        {"id": "bh_1", "state": []},
        {"id": "bh_1", "state": {}},
        {"id": "bh_1", "state": "gone"},
    ],
)
def test_a_message_with_no_readable_state_is_no_message(value: dict[str, object]) -> None:
    assert parse_message(value) is None


@pytest.mark.parametrize("detail", [{"code": "settled"}, ["x"], 0, False])
def test_a_read_with_a_detail_that_is_not_text_is_no_arrival(detail: object) -> None:
    message = parse_message({"id": "bh_1", "state": "read", "detail": detail})
    assert message is not None
    assert arrival(message) == "unproven"


def test_a_settle_answer_with_an_unreadable_state_changes_nothing(
    cb: Callboard, people: FakeBellhop
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    answer(people, "settle", {"id": ring_id(message_id), "state": []})
    assert cb("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")
    assert state(message_id) == ("pending", CLOCK, ring_id(message_id))


def test_a_ring_the_answer_leaves_out_keeps_its_state(
    cb: Callboard, traced: Callboard, people: FakeBellhop
) -> None:
    first = send(cb, "dm", "nanna", "one")
    second = send(cb, "dm", "nanna", "two")
    people.respond(
        "settle",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [f"unknown message id {ring_id(second)}"],
            "messages": [answered(ring_id(first))],
        },
    )
    result = traced("--as", "nanna", "read", "@enki")
    assert (result.code, result.err) == (0, "")
    assert state(first) == ("read", CLOCK, ring_id(first))
    assert state(second) == ("pending", CLOCK, ring_id(second))
    [event] = settle_events()
    assert event["bellhop_ids"] == [ring_id(first), ring_id(second)]
    assert event["states"] == ["read", None]


@pytest.mark.parametrize(
    ("sent", "answered_state", "stored"),
    [
        ("send-pending.json", "sent", "sent"),
        ("send-sending.json", "pending", "sending"),
    ],
    ids=["already-on-its-way", "never-backwards"],
)
def test_the_answered_state_is_stored_only_forwards(
    cb: Callboard, people: FakeBellhop, sent: str, answered_state: str, stored: str
) -> None:
    people.replay("send", sent)
    message_id = send(cb, "dm", "nanna", LONG)
    answer(people, "settle", answered(ring_id(message_id), answered_state, None))
    assert cb("--as", "nanna", "read", "@enki").code == 0
    assert state(message_id) == (stored, CLOCK, ring_id(message_id))


@pytest.mark.parametrize(
    ("ring_state", "settled"),
    [("pending", True), ("sending", True), ("sent", False), ("confirmed", False)],
)
def test_only_an_invitation_ring_that_can_still_be_waiting_is_settled(
    cb: Callboard, ringing: FakeBellhop, ring_state: str, settled: bool
) -> None:
    payload = load_contract("send-held.json")
    payload["message"] |= {"state": ring_state, "urgency": "idle"}
    ringing.respond("send", payload)
    identifier = invite(cb, ringing)
    settles(ringing, "bh_000000000001")
    assert cb("read", identifier).code == 0
    assert len(settle_calls(ringing)) == int(settled)


@pytest.mark.parametrize(
    ("break_settle", "recorded"),
    [
        (older_bellhop, {"unsupported": True}),
        (
            lambda bellhop: bellhop.respond("settle", {"schema_version": 1, "status": "ok"}),
            {"error": "bellhop settle returned no messages"},
        ),
    ],
    ids=["older", "no-messages"],
)
def test_a_settle_by_the_sender_that_fails_leaves_the_send_as_it_was(
    traced: Callboard,
    people: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    break_settle: Callable[[FakeBellhop], None],
    recorded: dict[str, object],
) -> None:
    def mark(message_id: str, recipient: str) -> None:
        with closing(open_store(store_path(os.environ))) as conn, write(conn):
            mark_read(conn, [message_id], recipient, CLOCK)

    read_during_send(monkeypatch, mark)
    break_settle(people)
    result = traced("--as", "enki", "dm", "nanna", "hi", "--json")
    assert (result.code, result.err, result.json()["warnings"]) == (0, "", [])
    message_id = result.json()["message"]["id"]
    assert state(message_id) == ("pending", CLOCK, ring_id(message_id))
    [event] = settle_events()
    assert {key: event[key] for key in recorded} == recorded


def test_no_settle_starts_once_the_time_for_bellhop_is_spent(
    cb: Callboard, traced: Callboard, people: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", "hi")
    assert traced("--as", "nanna", "read", "@enki", deadline=0.0) == (0, DM_LINE, "")
    assert settle_calls(people) == []
    [event] = settle_events()
    assert event["error"] == "bellhop settle: no time left before the deadline"


def test_an_interrupt_while_settling_leaves_the_finished_read(
    cb: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    send(cb, "dm", "nanna", "hi")
    monkeypatch.setattr("callboard.cli.context.settle", interrupted)
    assert cb("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")


def test_a_locked_store_cannot_hold_a_read_beyond_the_settle_limit(
    cb: Callboard, traced: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    settles(people, ring_id(message_id))
    holder = sqlite3.connect(store_path(os.environ), isolation_level=None)

    def lock_then_answer(*args: Any, **kwargs: Any) -> Reply:
        reply = call(*args, **kwargs)
        holder.execute("BEGIN IMMEDIATE")
        return reply

    monkeypatch.setattr(ping, "call", lock_then_answer)
    monkeypatch.setattr(ping, "SETTLE_SECONDS", 0.5)
    started = time.monotonic()
    with closing(holder):
        assert traced("--as", "nanna", "read", "@enki") == (0, DM_LINE, "")
    assert time.monotonic() - started < 10
    [event] = settle_events()
    assert event["error"] == "database is locked"
    assert state(message_id) == ("pending", CLOCK, ring_id(message_id))


def test_settle_respects_short_caller_budget_and_near_deadline(
    cb: Callboard, traced: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    monkeypatch.setattr(ping, "SETTLE_SECONDS", 5.0)
    people.behave(sleep=10)
    started = time.monotonic()
    assert traced("--as", "nanna", "read", "@enki", deadline=0.5) == (0, DM_LINE, "")
    elapsed = time.monotonic() - started
    assert elapsed < 3.0
    [event] = settle_events()
    assert str(event["error"]).startswith("bellhop settle timed out after 0.")
    assert state(message_id) == ("pending", CLOCK, ring_id(message_id))

    recorded: list[dict[str, object]] = []

    def record_event(name: str, /, **fields: object) -> None:
        recorded.append({"event": name, **fields})

    with closing(open_store(store_path(os.environ))) as conn:
        near_deadline = Caller(
            ("bellhop",), os.environ, deadline=time.monotonic() + 0.3, budget=20.0
        )
        started = time.monotonic()
        ping.settle(
            conn,
            [WaitingRing(message_id, "nanna", ring_id(message_id))],
            near_deadline,
            CLOCK,
            record_event,
        )
        assert time.monotonic() - started < 3.0
        assert str(recorded[-1]["error"]).startswith("bellhop settle timed out after 0.")

        short_budget_far_deadline = Caller(
            ("bellhop",), os.environ, deadline=time.monotonic() + 20.0, budget=0.3
        )
        started = time.monotonic()
        ping.settle(
            conn,
            [WaitingRing(message_id, "nanna", ring_id(message_id))],
            short_budget_far_deadline,
            CLOCK,
            record_event,
        )
        assert time.monotonic() - started < 3.0
        assert str(recorded[-1]["error"]).startswith("bellhop settle timed out after 0.")


def test_settle_supports_zero_budget_strict_deadline_caller(
    cb: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    message_id = send(cb, "dm", "nanna", LONG)
    settles(people, ring_id(message_id))
    with closing(open_store(store_path(os.environ))) as conn:
        strict_caller = Caller(
            ("bellhop",), os.environ, deadline=time.monotonic() + 5.0, budget=0.0
        )
        ping.settle(
            conn,
            [WaitingRing(message_id, "nanna", ring_id(message_id))],
            strict_caller,
            CLOCK,
            quiet,
        )
    assert settle_calls(people) == [["settle", ring_id(message_id), "--json"]]
    assert state(message_id) == ("read", None, ring_id(message_id))

    second = send(cb, "dm", "nanna", LONG)
    people.behave(sleep=10)
    recorded: list[dict[str, object]] = []

    def record_event(name: str, /, **fields: object) -> None:
        recorded.append({"event": name, **fields})

    with closing(open_store(store_path(os.environ))) as conn:
        monkeypatch.setattr(ping, "SETTLE_SECONDS", 5.0)
        short_strict = Caller(("bellhop",), os.environ, deadline=time.monotonic() + 0.3, budget=0.0)
        started = time.monotonic()
        ping.settle(
            conn,
            [WaitingRing(second, "nanna", ring_id(second))],
            short_strict,
            CLOCK,
            record_event,
        )
        assert time.monotonic() - started < 3.0
        assert str(recorded[-1]["error"]).startswith("bellhop settle timed out after 0.")

        monkeypatch.setattr(ping, "SETTLE_SECONDS", 0.4)
        far_strict = Caller(("bellhop",), os.environ, deadline=time.monotonic() + 20.0, budget=0.0)
        started = time.monotonic()
        ping.settle(
            conn,
            [WaitingRing(second, "nanna", ring_id(second))],
            far_strict,
            CLOCK,
            record_event,
        )
        assert time.monotonic() - started < 3.0
        assert str(recorded[-1]["error"]).startswith("bellhop settle timed out after 0.")


def test_settle_bounds_locked_store_wait_by_short_caller_budget(
    cb: Callboard, traced: Callboard, people: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    message_id = send(cb, "dm", "nanna", "hi")
    holder = sqlite3.connect(store_path(os.environ), isolation_level=None)

    def lock_then_answer(*_args: Any, **_kwargs: Any) -> Reply:
        holder.execute("BEGIN IMMEDIATE")
        return Reply(
            0,
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "messages": [answered(ring_id(message_id))],
            },
        )

    monkeypatch.setattr(ping, "SETTLE_SECONDS", 5.0)
    monkeypatch.setattr(ping, "call", lock_then_answer)
    started = time.monotonic()
    with closing(holder):
        assert traced("--as", "nanna", "read", "@enki", deadline=0.4) == (0, DM_LINE, "")
    assert time.monotonic() - started < 3.0
    [event] = settle_events()
    assert event["error"] == "database is locked"
    assert state(message_id) == ("pending", CLOCK, ring_id(message_id))
