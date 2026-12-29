import math
import os
import sqlite3
import subprocess
from collections.abc import Sequence
from contextlib import closing
from functools import partial
from typing import NoReturn

import pytest

from callboard.bellhop_client import call
from callboard.cli.dispatch import run
from callboard.models import Runtime
from callboard.paths import store_path
from callboard.refs import dm_id
from callboard.store import MIGRATIONS, connect, contact_rows, migrate, open_store
from helpers import CLOCK, Callboard, FakeBellhop, history_rows, seed


def _dm(other: str, *, archived: bool = False) -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        ident = dm_id("me", other)
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at, archived) VALUES (?, 'dm', 'me', ?, ?)",
            (ident, CLOCK, archived),
        )
        conn.executemany(
            "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, 'member', ?)",
            [(ident, person, CLOCK) for person in ("me", other)],
        )
        for number, sender, recipient in ((1, "me", other), (2, other, "me")):
            msg = f"{other}-{number}"
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES (?, ?, ?, 'private', ?)",
                (msg, ident, sender, f"2026-11-14T0{number}:00:00Z"),
            )
            conn.execute(
                "INSERT INTO receipts (message_id, recipient, ping) VALUES (?, ?, 'none')",
                (msg, recipient),
            )


def test_contacts_are_scoped_read_only_and_bounded(cb: Callboard, bellhop: FakeBellhop) -> None:
    seed(("me", "me"), ("other", "enki"), ("sleep", "nanna"), ("human", None), ("third", "third"))
    for person in ("other", "sleep", "human"):
        _dm(person, archived=person == "sleep")
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    before = history_rows()
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0, result.err
    found = result.json()["contacts"]
    assert [row["handle"] for row in found] == ["human", "other"]
    assert [(row["unread_by_them"], row["unread_by_me"]) for row in found] == [(1, 1), (1, 1)]
    assert found[1]["presence"] == "running"
    assert found[1]["ring"] == "reachable"
    assert found[0]["ring"] == "no route"
    assert history_rows() == before
    assert bellhop.calls() == [
        ["sessions", "--json", "--read-only"],
        ["agents", "--json", "--read-only"],
    ]
    result = cb("--as", "me", "contacts", "--include-archived", "--no-probe", "--json")
    assert result.code == 0, result.err
    assert [row["handle"] for row in result.json()["contacts"]] == ["human", "other", "sleep"]
    assert result.json()["contacts"][2]["ring"] == "wakeable"
    assert bellhop.calls()[-2:] == [
        ["sessions", "--json", "--read-only", "--no-probe"],
        ["agents", "--json", "--read-only"],
    ]


def test_implicit_caller_uses_whoami_and_preserves_receipts(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "enki"), ("other", "nanna"))
    _dm("other")
    bellhop.replay("whoami", "whoami.json")
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    before = history_rows()
    result = cb("contacts", "--json")
    assert result.code == 0, result.err
    assert result.json()["contacts"][0]["handle"] == "other"
    assert history_rows() == before
    assert bellhop.calls() == [
        ["whoami", "--json"],
        ["sessions", "--json", "--read-only"],
        ["agents", "--json", "--read-only"],
    ]


def test_failed_inventory_is_unknown_and_no_fallback(cb: Callboard, bellhop: FakeBellhop) -> None:
    seed(("me", "me"), ("other", "other"))
    _dm("other")
    bellhop.behave(
        raw='{"schema_version":1,"status":"error","error":{"message":"unavailable"}}', exit_code=2
    )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    contact = result.json()["contacts"][0]
    assert (contact["presence"], contact["ring"], contact["unread_by_me"]) == (
        "unknown",
        "unknown",
        1,
    )
    assert len(result.json()["warnings"]) == 2
    assert bellhop.calls() == [
        ["sessions", "--json", "--read-only"],
        ["agents", "--json", "--read-only"],
    ]


def test_receipt_counts_follow_acknowledgements(cb: Callboard, bellhop: FakeBellhop) -> None:
    seed(("me", "me"), ("other", None))
    _dm("other")
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE receipts SET read_at = ? WHERE message_id = 'other-1'", (CLOCK,))
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    row = result.json()["contacts"][0]
    assert (row["unread_by_them"], row["unread_by_me"]) == (0, 1)
    assert (row["last_sent_at"], row["last_received_at"]) == (
        "2026-11-14T01:00:00Z",
        "2026-11-14T02:00:00Z",
    )
    assert bellhop.calls() == []


def test_inventory_deadline_keeps_message_summary(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("me", "me"), ("other", "other"))
    _dm("other")
    now = 0.0
    attempts: list[list[str]] = []

    def time_out(argv: Sequence[str], _env: object, timeout: float, *_: object) -> NoReturn:
        nonlocal now
        attempts.append(list(argv[1:]))
        now = math.inf
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr("callboard.bellhop_client._exchange", time_out)
    monkeypatch.setattr("callboard.identity.call", partial(call, now=lambda: now))
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    assert result.json()["contacts"][0]["unread_by_me"] == 1
    assert result.json()["contacts"][0]["presence"] == "unknown"
    assert result.json()["warnings"] == [
        "bellhop sessions inventory unavailable",
        "bellhop agents inventory unavailable",
    ]
    assert attempts == [["sessions", "--json", "--read-only"]]


def test_many_contacts_use_same_inventory_calls(cb: Callboard, bellhop: FakeBellhop) -> None:
    people = [(f"person{number:03}", f"route{number:03}") for number in range(100)]
    seed(("me", "me"), *people)
    for person, _route in people:
        _dm(person)
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0, result.err
    assert len(result.json()["contacts"]) == 100
    assert bellhop.calls() == [
        ["sessions", "--json", "--read-only"],
        ["agents", "--json", "--read-only"],
    ]


def test_checked_routes_and_partial_inventory(cb: Callboard, bellhop: FakeBellhop) -> None:
    seed(("me", "me"), ("other", "target"), ("missing", "missing"))
    _dm("other")
    _dm("missing")
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": ["incomplete snapshot"],
            "sessions": [
                {
                    "session_id": "s1",
                    "agent": "target",
                    "reachable": False,
                    "reachability_checked": True,
                    "phase": "working",
                    "observed_at": CLOCK,
                }
            ],
        },
    )
    bellhop.respond(
        "agents",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "agents": [
                {
                    "agent": "target",
                    "configured": True,
                    "binding": {"state": "live", "session_id": "s1"},
                }
            ],
        },
    )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    missing, other = result.json()["contacts"]
    assert (missing["presence"], missing["ring"]) == ("unknown", "unknown")
    assert (other["presence"], other["ring"], other["route_checked"]) == (
        "running",
        "unreachable",
        True,
    )
    assert (other["phase"], other["phase_observed_at"]) == ("working", CLOCK)
    text = cb("--as", "me", "contacts")
    assert "unreachable" in text.out
    assert "working" not in text.out


def test_away_attention_pruning_and_positive_routes(cb: Callboard, bellhop: FakeBellhop) -> None:
    seed(("me", "me"), ("other", "target"), ("human", None), ("old", "old-route"))
    for person in ("other", "human", "old"):
        _dm(person)
    with closing(open_store(store_path(os.environ))) as conn:
        conn.executemany(
            "INSERT INTO away (handle, started_at) VALUES (?, ?)",
            [("other", CLOCK), ("human", CLOCK)],
        )
        conn.execute("UPDATE participants SET pruned_at = ? WHERE handle = 'old'", (CLOCK,))
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                {
                    "session_id": "s1",
                    "agent": "target",
                    "reachable": True,
                    "reachability_checked": True,
                }
            ],
        },
    )
    bellhop.respond(
        "agents",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "agents": [
                {
                    "agent": "target",
                    "configured": True,
                    "binding": {"state": "live", "session_id": "s1"},
                }
            ],
        },
    )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    human, old, other = result.json()["contacts"]
    assert (human["away"], human["presence"], human["ring"]) == (True, "unknown", "no route")
    assert (old["presence"], old["ring"], old["unread_by_me"]) == ("unknown", "no route", 1)
    assert (other["presence"], other["ring"], other["route_checked"]) == (
        "running",
        "held (away)",
        True,
    )
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("DELETE FROM away WHERE handle = 'other'")
        conn.execute("UPDATE members SET attention = 'mute' WHERE handle = 'other'")
    muted = cb("--as", "me", "contacts", "--json").json()["contacts"][2]
    assert (muted["away"], muted["ring"]) == (False, "suppressed")
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE members SET attention = NULL WHERE handle = 'other'")
    reachable = cb("--as", "me", "contacts", "--json").json()["contacts"][2]
    assert reachable["ring"] == "reachable"


def test_old_bellhop_never_retries_mutating_inventory(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("me", "me"), ("other", "other"))
    _dm("other")
    monkeypatch.setenv("FAKE_BELLHOP_OLD_INVENTORY", "1")
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    assert result.json()["contacts"][0]["presence"] == "unknown"
    assert len(result.json()["warnings"]) == 2
    assert bellhop.calls() == [
        ["sessions", "--json", "--read-only"],
        ["agents", "--json", "--read-only"],
    ]


def test_legacy_store_is_read_without_migration(cb: Callboard) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:17])
        conn.execute(
            "INSERT INTO participants (handle, kind, route, created_at) VALUES ('me', 'human', NULL, ?)",
            (CLOCK,),
        )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0, result.err
    assert result.json()["contacts"] == []
    with closing(connect(path)) as conn:
        assert (
            conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
            == "17"
        )


def test_contacts_never_emit_command_trace(bellhop: FakeBellhop) -> None:
    seed(("me", None))
    events: list[str] = []

    def trace(event: str, /, **fields: object) -> None:
        events.append(event)

    runtime = Runtime(os.environ, lambda: CLOCK, lambda: "token", lambda: "", trace=trace)
    assert run(["--as", "me", "contacts", "--json"], runtime) == 0
    assert run(["--as", "me", "contacts", "--invalid"], runtime) == 2
    assert events == []
    assert bellhop.calls() == []


def test_contacts_exclude_other_peoples_dm_and_group_and_mail(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", None), ("other", None), ("third", None), ("fourth", None))
    _dm("other")
    with closing(open_store(store_path(os.environ))) as conn:
        for ident, kind, people in (
            ("dm:third:fourth", "dm", ("third", "fourth")),
            ("group:team", "group", ("me", "third")),
            ("mail:example", "mail", ("me", "fourth")),
        ):
            conn.execute(
                "INSERT INTO conversations (id, kind, created_by, created_at) VALUES (?, ?, ?, ?)",
                (ident, kind, people[0], CLOCK),
            )
            conn.executemany(
                "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, 'member', ?)",
                [(ident, person, CLOCK) for person in people],
            )
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES (?, ?, ?, 'private', ?)",
                (f"msg-{kind}", ident, people[1], CLOCK),
            )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    assert [row["handle"] for row in result.json()["contacts"]] == ["other"]
    assert bellhop.calls() == []


def test_conflicting_agent_and_session_inventories_are_unknown(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"), ("other", "target"))
    _dm("other")
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                {
                    "session_id": "s1",
                    "agent": "target",
                    "reachable": True,
                    "reachability_checked": True,
                }
            ],
        },
    )
    bellhop.respond(
        "agents",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "agents": [{"agent": "target", "configured": True, "binding": None}],
        },
    )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    contact = result.json()["contacts"][0]
    assert (contact["presence"], contact["ring"], contact["route_checked"]) == (
        "unknown",
        "unknown",
        None,
    )


def test_duplicate_session_ids_are_not_positive_evidence(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"), ("other", "target"))
    _dm("other")
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                {
                    "session_id": "s1",
                    "agent": "target",
                    "reachable": True,
                    "reachability_checked": True,
                },
                {
                    "session_id": "s1",
                    "agent": "different",
                    "reachable": True,
                    "reachability_checked": True,
                },
            ],
        },
    )
    bellhop.respond(
        "agents", {"schema_version": 1, "status": "error", "error": {"message": "unavailable"}}
    )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    assert (result.json()["contacts"][0]["presence"], result.json()["contacts"][0]["ring"]) == (
        "unknown",
        "unknown",
    )
    assert result.json()["warnings"]


def test_empty_explicit_caller_never_falls_back(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("me", "me"))
    monkeypatch.setenv("CALLBOARD_AS", "me")
    bellhop.replay("whoami", "whoami.json")
    result = cb("--as", "", "contacts", "--json")
    assert result.code == 2
    assert result.json()["error"]["code"] == "usage"
    assert bellhop.calls() == []


def test_inventory_diagnostics_do_not_reveal_bellhop_details(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"), ("other", "target"))
    _dm("other")
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": ["private session /secret/location"],
            "sessions": [],
        },
    )
    bellhop.respond(
        "agents",
        {
            "schema_version": 1,
            "status": "error",
            "error": {"message": "private session /secret/location"},
        },
    )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    assert result.json()["warnings"] == [
        "bellhop sessions inventory reported warnings",
        "bellhop agents inventory unavailable",
    ]
    assert (
        result.err
        == "callboard: bellhop sessions inventory reported warnings\ncallboard: bellhop agents inventory unavailable\n"
    )


def test_non_object_inventory_row_preserves_positive_evidence(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"), ("other", "target"), ("missing", "missing"))
    _dm("other")
    _dm("missing")
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                None,
                {
                    "session_id": "s1",
                    "agent": "target",
                    "reachable": True,
                    "reachability_checked": True,
                },
            ],
        },
    )
    bellhop.respond(
        "agents",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "agents": [
                {
                    "agent": "target",
                    "configured": True,
                    "binding": {"state": "live", "session_id": "s1"},
                }
            ],
        },
    )
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 0
    missing, other = result.json()["contacts"]
    assert (missing["presence"], missing["ring"]) == ("unknown", "unknown")
    assert (other["presence"], other["ring"]) == ("running", "reachable")
    assert result.json()["warnings"] == ["bellhop sessions inventory reported warnings"]


def test_contacts_read_committed_wal_without_changing_application_state(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", None), ("other", None))
    with closing(open_store(store_path(os.environ))) as writer:
        _dm("other")
        wal = store_path(os.environ).with_name("callboard.sqlite-wal")
        assert wal.exists() and wal.stat().st_size > 0
        before = list(writer.iterdump())
        result = cb("--as", "me", "contacts", "--json")
        assert result.code == 0
        assert [(row["handle"], row["unread_by_me"]) for row in result.json()["contacts"]] == [
            ("other", 1)
        ]
        assert list(writer.iterdump()) == before
    assert bellhop.calls() == []


def test_contacts_do_not_create_an_absent_store(cb: Callboard, bellhop: FakeBellhop) -> None:
    path = store_path(os.environ)
    result = cb("--as", "me", "contacts", "--json")
    assert result.code == 3
    assert not path.exists()
    assert not path.parent.exists()
    assert bellhop.calls() == []


def test_implicit_caller_errors_do_not_expose_bellhop_details(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"))
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "error",
            "exit_code": 2,
            "error": {"message": "private session /secret/location"},
        },
    )
    result = cb("contacts", "--json")
    assert result.code == 1
    assert result.json()["error"] == {
        "code": "bellhop_failed",
        "message": "cannot resolve calling identity; pass --as HANDLE or run: callboard join <handle>",
    }
    assert result.err == ""
    assert bellhop.calls() == [["whoami", "--json"]]


def test_unchecked_running_session_reports_unknown_ring(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"), ("other", "enki"))
    _dm("other")
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                {
                    "session_id": "2e2042a9-937c-4e03-ba25-74b5ba14a58f",
                    "agent": "enki",
                    "reachable": False,
                    "reachability_checked": False,
                    "phase": "idle",
                    "observed_at": CLOCK,
                }
            ],
        },
    )
    bellhop.replay("agents", "agents.json")
    result = cb("--as", "me", "contacts", "--no-probe", "--json")
    assert result.code == 0, result.err
    row = result.json()["contacts"][0]
    assert (row["presence"], row["ring"], row["route_checked"]) == ("running", "unknown", False)


OPENCODE_ROUTE = "ses_contact1"


def _claim_opencode(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": OPENCODE_ROUTE,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    joined = cb("join", "oc", "--native-session", OPENCODE_ROUTE, "--json")
    assert joined.code == 0, joined.err
    _dm("oc")


def _inventories(
    bellhop: FakeBellhop,
    sessions: list[dict[str, object]],
    agents: list[dict[str, object]],
    *,
    session_warnings: tuple[str, ...] = (),
) -> None:
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": list(session_warnings),
            "sessions": sessions,
        },
    )
    bellhop.respond(
        "agents", {"schema_version": 1, "status": "ok", "warnings": [], "agents": agents}
    )


def _session(session_id: str = OPENCODE_ROUTE, **changes: object) -> dict[str, object]:
    return {
        "session_id": session_id,
        "harness": "opencode",
        "agent": None,
        "reachable": True,
        "reachability_checked": True,
        "phase": "idle",
        "observed_at": CLOCK,
    } | changes


def _agent(name: str = OPENCODE_ROUTE, session_id: str | None = None) -> dict[str, object]:
    binding = None if session_id is None else {"state": "live", "session_id": session_id}
    return {"agent": name, "configured": True, "binding": binding}


def _contact(cb: Callboard, *flags: str, clock: str = CLOCK) -> dict[str, object]:
    result = cb("--as", "me", "contacts", "--json", *flags, clock=clock)
    assert result.code == 0, result.err
    (row,) = result.json()["contacts"]
    assert isinstance(row, dict)
    return row


def test_away_exact_opencode_ring_is_suppressed_until_away_ends(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    _inventories(bellhop, [_session()], [])
    assert cb("--as", "oc", "away", "--for", "30m").code == 0
    away = _contact(cb)
    assert (away["presence"], away["away"], away["ring"]) == ("running", True, "suppressed")
    expired = _contact(cb, clock="2026-11-14T10:00:00Z")
    assert (expired["away"], expired["ring"]) == (False, "reachable")
    assert cb("--as", "oc", "back").code == 0
    ended = _contact(cb)
    assert (ended["away"], ended["ring"]) == (False, "reachable")


def test_away_opencode_route_without_native_provenance_is_held(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"), ("oc", OPENCODE_ROUTE))
    _dm("oc")
    _inventories(bellhop, [_session("s1", agent=OPENCODE_ROUTE)], [_agent(session_id="s1")])
    present = _contact(cb)
    assert (present["presence"], present["ring"]) == ("running", "reachable")
    assert cb("--as", "oc", "away").code == 0
    assert _contact(cb)["ring"] == "held (away)"


@pytest.mark.parametrize("bound_to", [None, "s1"])
def test_same_named_agent_does_not_replace_an_exact_opencode_session(
    cb: Callboard, bellhop: FakeBellhop, bound_to: str | None
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    named = _session("s1", agent=OPENCODE_ROUTE, reachable=False, phase="working")
    _inventories(
        bellhop,
        [_session(), *([named] if bound_to else [])],
        [_agent(session_id=bound_to)],
    )
    row = _contact(cb)
    assert (row["presence"], row["ring"], row["phase"]) == ("running", "reachable", "idle")


@pytest.mark.parametrize("bound_to", [None, "s1"])
def test_unlisted_exact_opencode_session_is_not_wakeable(
    cb: Callboard, bellhop: FakeBellhop, bound_to: str | None
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    named = _session("s1", agent=OPENCODE_ROUTE)
    _inventories(bellhop, [named] if bound_to else [], [_agent(session_id=bound_to)])
    row = _contact(cb)
    assert (row["presence"], row["ring"], row["phase"]) == ("not listed", "no route", None)


@pytest.mark.parametrize(
    ("sessions", "agents", "warnings"),
    [
        ([_session(agent="enki")], [], ()),
        ([_session(agent=OPENCODE_ROUTE)], [_agent(session_id=OPENCODE_ROUTE)], ()),
        ([_session(harness="codex")], [], ()),
        ([_session(harness=None)], [], ()),
        ([_session()], [_agent("enki", OPENCODE_ROUTE)], ()),
        ([_session(), _session()], [], ()),
        ([], [_agent()], ("incomplete snapshot",)),
    ],
    ids=[
        "other-agent",
        "same-named-agent",
        "other-harness",
        "no-harness",
        "bound-to-an-agent",
        "duplicate",
        "incomplete",
    ],
)
def test_uncertain_exact_opencode_evidence_is_unknown(
    cb: Callboard,
    bellhop: FakeBellhop,
    sessions: list[dict[str, object]],
    agents: list[dict[str, object]],
    warnings: tuple[str, ...],
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    _inventories(bellhop, sessions, agents, session_warnings=warnings)
    row = _contact(cb)
    assert (row["presence"], row["ring"], row["route_checked"]) == ("unknown", "unknown", None)


def test_exact_provenance_comes_from_the_same_snapshot_as_the_route(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    _inventories(bellhop, [_session()], [])
    assert cb("--as", "oc", "away").code == 0

    def rebind_after_reading(
        conn: sqlite3.Connection, caller: str, *, include_archived: bool
    ) -> list[sqlite3.Row]:
        found = contact_rows(conn, caller, include_archived=include_archived)
        with closing(open_store(store_path(os.environ))) as writer:
            writer.execute("UPDATE participants SET route = 'moved' WHERE handle = 'oc'")
        return found

    monkeypatch.setattr("callboard.cli.contacts.contact_rows", rebind_after_reading)
    assert _contact(cb)["ring"] == "suppressed"
    assert _contact(cb)["ring"] == "held (away)"


@pytest.mark.parametrize("attention", ["mute", "mentions"])
def test_attention_suppresses_a_reachable_exact_opencode_session(
    cb: Callboard, bellhop: FakeBellhop, attention: str
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    _inventories(bellhop, [_session()], [])
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE members SET attention = ? WHERE handle = 'oc'", (attention,))
    row = _contact(cb)
    assert (row["presence"], row["away"], row["ring"]) == ("running", False, "suppressed")


def test_failed_agent_binding_does_not_claim_an_exact_opencode_session(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    failed = _agent("enki") | {"binding": {"state": "failed", "session_id": OPENCODE_ROUTE}}
    _inventories(bellhop, [_session()], [failed])
    row = _contact(cb)
    assert (row["presence"], row["ring"]) == ("running", "reachable")


def test_listed_exact_opencode_session_counts_in_an_incomplete_inventory(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    _inventories(bellhop, [_session()], [], session_warnings=("incomplete snapshot",))
    row = _contact(cb)
    assert (row["presence"], row["ring"]) == ("running", "reachable")


def test_unprobed_exact_opencode_session_reports_unknown_ring(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("me", "me"))
    _claim_opencode(cb, bellhop)
    _inventories(bellhop, [_session(reachable=False, reachability_checked=False)], [_agent()])
    row = _contact(cb, "--no-probe")
    assert (row["presence"], row["ring"], row["route_checked"]) == ("running", "unknown", False)


def test_store_without_native_provenance_reports_away_opencode_route_as_held(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    ident = dm_id("me", "oc")
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:19])
        conn.executemany(
            "INSERT INTO participants (handle, kind, route, created_at) VALUES (?, 'agent', ?, ?)",
            [("me", "me", CLOCK), ("oc", OPENCODE_ROUTE, CLOCK)],
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES (?, 'dm', 'me', ?)",
            (ident, CLOCK),
        )
        conn.executemany(
            "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, 'member', ?)",
            [(ident, person, CLOCK) for person in ("me", "oc")],
        )
        conn.execute("INSERT INTO away (handle, started_at) VALUES ('oc', ?)", (CLOCK,))
    _inventories(bellhop, [_session()], [])
    row = _contact(cb)
    assert (row["presence"], row["away"], row["ring"]) == ("running", True, "held (away)")
    with closing(connect(path)) as conn:
        assert (
            conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
            == "19"
        )
