import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from callboard.config import Federation
from callboard.conversations import (
    DESCRIPTION_LIMIT,
    DeletedGroup,
    add_member,
    aliases_of,
    attention_of,
    attention_settings,
    canonical_id,
    conversation,
    delete_group,
    group_id,
    group_info,
    set_attention,
)
from callboard.errors import CallboardError
from callboard.groups import (
    MembershipRequest,
    MembershipResult,
    change_group,
    describe_group,
    rename_group,
)
from callboard.mentions import Broadcast, broadcast, mentioned, with_broadcast
from callboard.messages import read_conversation
from callboard.models import GroupInfo
from callboard.paths import store_path
from callboard.store import open_store
from helpers import CLOCK, NEXT_WEEK, Callboard, FakeBellhop, rows, seed

pytestmark = pytest.mark.usefixtures("ringing")


@pytest.fixture(autouse=True)
def people() -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("utu", "utu"), ("niels", None))


@pytest.fixture
def ops(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,niels").code == 0


def _receipts() -> list[tuple[str, str, str | None]]:
    return rows("SELECT recipient, ping, ping_state FROM receipts ORDER BY recipient")


def test_create_adds_the_creator_as_a_member(cb: Callboard) -> None:
    result = cb(
        "--as",
        "enki",
        "group",
        "create",
        "ops",
        "--members",
        "nanna, niels,nanna",
        "--project",
        "bellhop",
    )
    assert result == (0, "created group:ops (members: enki, nanna, niels)\n", "")
    assert rows("SELECT id, kind, name, project, created_by FROM conversations") == [
        ("group:ops", "group", "ops", "bellhop", "enki")
    ]
    assert rows("SELECT handle FROM members ORDER BY handle") == [
        ("enki",),
        ("nanna",),
        ("niels",),
    ]


def test_repeated_members_flags_add_up(cb: Callboard) -> None:
    result = cb("--as", "enki", "group", "create", "ops", "--members", "nanna", "--members", "utu")
    assert result == (0, "created group:ops (members: enki, nanna, utu)\n", "")


def test_create_twice_fails(cb: Callboard, ops: None) -> None:
    result = cb("--as", "nanna", "group", "create", "ops", "--members", "utu")
    assert result == (1, "", "callboard: group:ops already exists\n")


def test_create_with_an_unknown_member_creates_nothing(cb: Callboard) -> None:
    result = cb("--as", "enki", "group", "create", "ops", "--members", "nanna,ghost")
    assert result == (3, "", "callboard: no participant 'ghost'\n")
    assert rows("SELECT count(*) FROM conversations") == [(0,)]


def test_an_invalid_group_name_is_a_usage_error(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "Ops", "--members", "nanna").code == 2


def test_add_and_remove_members(cb: Callboard, ops: None) -> None:
    assert cb("--as", "nanna", "group", "add", "ops", "utu") == (0, "added utu to group:ops\n", "")
    assert cb("--as", "nanna", "group", "add", "ops", "utu") == (
        0,
        "utu is already in group:ops\n",
        "",
    )
    assert cb("--as", "utu", "group", "remove", "ops", "niels") == (
        0,
        "removed niels from group:ops\n",
        "",
    )
    assert rows("SELECT handle FROM members ORDER BY handle") == [("enki",), ("nanna",), ("utu",)]
    assert cb("--as", "utu", "group", "remove", "ops", "niels") == (
        3,
        "",
        "callboard: 'niels' is not a member of group:ops\n",
    )


def test_a_non_member_cannot_change_send_to_or_read_a_group(cb: Callboard, ops: None) -> None:
    denied = "callboard: 'utu' is not a member of group:ops\n"
    assert cb("--as", "utu", "group", "add", "ops", "utu") == (3, "", denied)
    assert cb("--as", "utu", "group", "send", "ops", "hi") == (3, "", denied)
    assert cb("--as", "utu", "read", "group:ops") == (3, "", denied)
    assert cb("--as", "utu", "history", "group:ops") == (3, "", denied)
    assert rows("SELECT count(*) FROM messages") == [(0,)]


def test_sending_to_a_missing_group_is_not_found(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "send", "nope", "hi") == (
        3,
        "",
        "callboard: no conversation group:nope\n",
    )


def test_only_mentioned_members_ring(cb: Callboard, ops: None) -> None:
    result = cb("--as", "enki", "group", "send", "ops", "@nanna/ look; cc @utu and enki@x.com")
    assert result == (0, "sent cb_000000000001 to group:ops (mentions @nanna)\n", "")
    assert rows("SELECT message_id, handle FROM mentions") == [("cb_000000000001", "nanna")]
    assert _receipts() == [("nanna", "idle", "pending"), ("niels", "none", None)]


def test_group_delivery_skips_pruned_members_and_resumes_after_rejoin(
    cb: Callboard, ops: None, bellhop_routes: FakeBellhop
) -> None:
    bellhop_routes.respond(
        "agents",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "agents": [{"agent": "enki", "configured": True, "binding": None}],
        },
    )
    assert cb("--as", "enki", "group", "send", "ops", "first note").code == 0
    assert cb("prune", clock=NEXT_WEEK) == (0, f"pruned 1 participant\nutu  {CLOCK}\n", "")
    assert cb("--as", "nanna", "read", "group:ops").code == 0
    assert cb("prune", clock=NEXT_WEEK) == (0, f"pruned 1 participant\nnanna  {CLOCK}\n", "")
    sent = cb("--as", "enki", "group", "send", "ops", "@nanna next note", "--json", clock=NEXT_WEEK)
    assert sent.code == 0
    assert [r["recipient"] for r in sent.json()["message"]["receipts"]] == ["niels"]

    bellhop_routes.replay("whoami", "whoami-no-agent.json")
    assert cb("join", "nanna", "--replace-route", "sess-nanna", clock=NEXT_WEEK).code == 0
    assert cb("inbox", clock=NEXT_WEEK) == (0, "no unread messages\n", "")
    history = cb("history", "group:ops", "--json", clock=NEXT_WEEK)
    assert [m["body"] for m in history.json()["messages"]] == ["first note", "@nanna next note"]
    assert cb("--as", "enki", "group", "send", "ops", "@nanna welcome back", clock=NEXT_WEEK) == (
        0,
        "sent cb_000000000003 to group:ops (mentions @nanna)\n",
        "",
    )


def test_now_rings_mentions_as_an_interrupt(cb: Callboard, ops: None) -> None:
    assert cb("--as", "enki", "group", "send", "ops", "@nanna @niels now", "--now").code == 0
    assert rows("SELECT handle FROM mentions ORDER BY handle") == [("nanna",), ("niels",)]
    assert _receipts() == [("nanna", "now", "pending"), ("niels", "none", None)]


def test_group_text_comes_from_stdin_and_reply_to_stays_in_the_group(
    cb: Callboard, ops: None
) -> None:
    assert cb("--as", "enki", "group", "send", "ops", stdin="plan\n").code == 0
    reply = cb("--as", "nanna", "group", "send", "ops", "ok", "--reply-to", "cb_000000000001")
    assert reply.code == 0
    assert rows("SELECT body, parent_id FROM messages ORDER BY seq") == [
        ("plan", None),
        ("ok", "cb_000000000001"),
    ]
    assert cb("--as", "enki", "dm", "nanna", "x", "--reply-to", "cb_000000000001").code == 2


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("@nanna hi", ("nanna",)),
        ("hi @nanna, and @utu.", ("nanna", "utu")),
        ("(@nanna)", ("nanna",)),
        ("@ghost and @enki", ()),
        ("mail nanna@example.com or a.@nanna", ()),
        ("@nanna @nanna", ("nanna",)),
        ("@Nanna", ()),
        ("@nanna- thanks", ("nanna",)),
        ("@nanna_, ok", ("nanna",)),
        ("@nannaX", ()),
        ("@nAnna", ()),
        ("@nannaé", ()),
        ("@nanna-é", ()),
        ("@nanna-X", ()),
        ("@nanna\u2019s turn", ("nanna",)),
        ("@nanna@utu", ()),
        ("@nanna/ @utu/path", ("nanna", "utu")),
        ("@re-view-", ("re-view-",)),
        ("@re-view- and @re-view", ("re-view-", "re-view")),
    ],
)
def test_mention_parsing(body: str, expected: tuple[str, ...]) -> None:
    assert mentioned(body, {"enki", "nanna", "utu", "re-view-", "re-view"}, "enki") == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("@all deploy is done", "all"),
        ("heads up @here.", "here"),
        ("@here and @all", "all"),
        ("@all_ and @here-", None),
        ("quote `@all` or\n```\n@here\n```", None),
        ("`code` then @here", "here"),
        ("``@all`` and\n~~~\n@here\n~~~", None),
        ("````\n```\n@all\n````\nthen @here", "here"),
        ("```\nprint('```') @all", None),
        ("unclosed `@all", "all"),
        ("(@here)", "here"),
        ("@allison and @herecy", None),
        ("mail me at x@all or @studio/all", None),
        ("@all/x and @here@x", None),
        ("@All", None),
    ],
)
def test_broadcast_parsing(body: str, expected: str | None) -> None:
    assert broadcast(body) == expected


@pytest.mark.parametrize(
    ("reach", "explicit", "sender", "expected"),
    [
        ("here", ["utu"], "enki", ("utu", "nanna")),
        ("all", [], "nanna", ("enki", "utu")),
        (None, ["utu"], "enki", ("utu",)),
    ],
)
def test_with_broadcast_adds_the_reached_members_after_explicit_mentions(
    reach: Broadcast | None, explicit: list[str], sender: str, expected: tuple[str, ...]
) -> None:
    members = ["enki", "nanna", "utu"]
    here = {"enki", "nanna"}
    assert with_broadcast(reach, explicit, members=members, sender=sender, here=here) == expected


BELLHOP_ERROR = {
    "schema_version": 1,
    "status": "error",
    "exit_code": 1,
    "error": {"code": "internal_error", "message": "boom"},
}


def _running(bellhop: FakeBellhop, *routes: str) -> None:
    sessions = [
        {
            "session_id": route,
            "harness": "claude",
            "title": route,
            "cwd": f"/work/{route}",
            "agent": None,
            "reachable": True,
        }
        for route in routes
    ]
    bellhop.respond(
        "sessions", {"schema_version": 1, "status": "ok", "warnings": [], "sessions": sessions}
    )
    bellhop.respond("agents", {"schema_version": 1, "status": "ok", "warnings": [], "agents": []})


def _session_calls(bellhop: FakeBellhop) -> list[list[str]]:
    return [call for call in bellhop.calls() if call[0] == "sessions"]


@pytest.mark.usefixtures("crew")
def test_at_all_mentions_and_rings_every_other_member(cb: Callboard, ringing: FakeBellhop) -> None:
    result = cb("--as", "enki", "group", "send", "crew", "@all release is out")
    assert result == (0, "sent cb_000000000001 to group:crew (@all, mentions @nanna, @utu)\n", "")
    assert rows("SELECT handle FROM mentions ORDER BY handle") == [("nanna",), ("utu",)]
    assert _receipts() == [("nanna", "idle", "pending"), ("utu", "idle", "pending")]
    assert _session_calls(ringing) == []


@pytest.mark.usefixtures("crew")
def test_at_here_rings_only_members_whose_session_is_running(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _running(ringing, "sess-nanna", "someone-else")
    result = cb("--as", "enki", "group", "send", "crew", "@here device lab is free")
    assert result == (0, "sent cb_000000000001 to group:crew (@here, mentions @nanna)\n", "")
    assert rows("SELECT handle FROM mentions") == [("nanna",)]
    assert _receipts() == [("nanna", "idle", "pending"), ("utu", "none", None)]
    assert _session_calls(ringing) == [["sessions", "--json", "--no-probe"]]


def test_at_here_skips_a_human_member_who_has_no_route(
    cb: Callboard, ops: None, ringing: FakeBellhop
) -> None:
    _running(ringing, "sess-nanna")
    assert cb("--as", "enki", "group", "send", "ops", "@here hi").out == (
        "sent cb_000000000001 to group:ops (@here, mentions @nanna)\n"
    )
    assert rows("SELECT handle FROM mentions") == [("nanna",)]


@pytest.mark.usefixtures("crew")
def test_at_here_counts_a_running_agent_by_its_agent_name(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    ringing.replay("sessions", "sessions.json")
    ringing.replay("agents", "agents.json")
    assert cb("--as", "nanna", "group", "send", "crew", "@here ping").out == (
        "sent cb_000000000001 to group:crew (@here, mentions @enki)\n"
    )


def test_at_here_counts_an_agent_alias_bound_to_a_running_session(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    seed(("lex", "scribe"), ("kai", "ghost"))
    assert cb("--as", "nanna", "group", "create", "desk", "--members", "lex,kai,utu").code == 0
    ringing.replay("sessions", "sessions.json")
    live = {"state": "live", "session_id": "2e2042a9-937c-4e03-ba25-74b5ba14a58f"}
    gone = {"state": "live", "session_id": "0dead000-0000-4000-8000-000000000000"}
    agents = [
        {
            "agent": "scribe",
            "configured": False,
            "binding": {**live, "cause": "bind", "detail": None},
        },
        {
            "agent": "ghost",
            "configured": True,
            "binding": {**gone, "cause": "bind", "detail": None},
        },
    ]
    ringing.respond(
        "agents", {"schema_version": 1, "status": "ok", "warnings": [], "agents": agents}
    )
    assert cb("--as", "nanna", "group", "send", "desk", "@here ping").out == (
        "sent cb_000000000001 to group:desk (@here, mentions @lex)\n"
    )


@pytest.mark.usefixtures("crew")
def test_at_here_warns_when_agent_names_cannot_be_listed(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _running(ringing, "sess-nanna")
    ringing.respond("agents", BELLHOP_ERROR)
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions @nanna)\n"
    assert result.err == "callboard: @here: cannot list bellhop agents: bellhop agents: boom\n"


@pytest.mark.usefixtures("crew")
def test_at_here_passes_on_warnings_from_bellhop_sessions(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _running(ringing, "sess-nanna")
    session = {"session_id": "sess-nanna", "harness": "claude", "agent": None, "reachable": True}
    payload = {"schema_version": 1, "status": "ok", "warnings": ["route checks stopped"]}
    ringing.respond("sessions", {**payload, "sessions": [session]})
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions @nanna)\n"
    assert result.err == "callboard: @here: route checks stopped\n"


@pytest.mark.usefixtures("crew")
def test_at_here_keeps_explicit_mentions_of_members_that_are_not_running(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _running(ringing, "sess-nanna")
    result = cb("--as", "enki", "group", "send", "crew", "@here and @utu", "--now")
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions @utu, @nanna)\n"
    assert _receipts() == [("nanna", "now", "pending"), ("utu", "now", "pending")]


@pytest.mark.usefixtures("crew")
def test_at_here_with_nobody_running_mentions_no_one(cb: Callboard, ringing: FakeBellhop) -> None:
    _running(ringing)
    result = cb("--as", "enki", "group", "send", "crew", "@here anyone?")
    assert result == (0, "sent cb_000000000001 to group:crew (@here, mentions no one)\n", "")
    assert _receipts() == [("nanna", "none", None), ("utu", "none", None)]


@pytest.mark.usefixtures("crew")
def test_at_here_still_sends_when_bellhop_cannot_list_sessions(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    ringing.respond("sessions", BELLHOP_ERROR)
    result = cb("--as", "enki", "group", "send", "crew", "@here anyone?")
    assert result.code == 0
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions no one)\n"
    assert result.err.startswith("callboard: cannot list running sessions: ")
    assert result.err.endswith("; @here mentions no one on this machine\n")
    assert _receipts() == [("nanna", "none", None), ("utu", "none", None)]


OPENCODE_ROUTE = "ses_d3f46b477ffeeADQSrdcZDDo7w"


def _claim_opencode(cb: Callboard, bellhop: FakeBellhop, handle: str = "oc") -> None:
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
    assert cb("join", handle, "--native-session", OPENCODE_ROUTE, "--json").code == 0


def _here_inventories(
    bellhop: FakeBellhop,
    sessions: list[dict[str, object]],
    agents: list[dict[str, object]],
    *,
    session_warnings: tuple[str, ...] = (),
    agent_warnings: tuple[str, ...] = (),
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
        "agents",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": list(agent_warnings),
            "agents": agents,
        },
    )


def _opencode_send(bellhop: FakeBellhop, route: str = OPENCODE_ROUTE) -> None:
    bellhop.respond(
        "send",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "message": {
                "id": "bh_000000000001",
                "key": None,
                "sender": "enki",
                "urgency": "idle",
                "state": "pending",
                "degraded_from": None,
                "route": "opencode-plugin",
                "detail": None,
                "created_at": CLOCK,
                "sent_at": None,
                "confirmed_at": None,
                "target": {
                    "kind": "session",
                    "agent": None,
                    "session_id": route,
                    "harness": "opencode",
                    "title": None,
                },
            },
        },
    )


def _oc_session(
    *,
    session_id: str = OPENCODE_ROUTE,
    harness: object = "opencode",
    agent: object = None,
    include_agent: bool = True,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "session_id": session_id,
        "harness": harness,
        "reachable": True,
    }
    if include_agent:
        entry["agent"] = agent
    return entry


def _nanna_session() -> dict[str, object]:
    return {"session_id": "sess-nanna", "harness": "claude", "agent": None, "reachable": True}


def test_at_here_counts_a_running_verified_opencode_session(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _claim_opencode(cb, ringing)
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna,oc").code == 0
    _here_inventories(ringing, [_oc_session()], [])
    _opencode_send(ringing)
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result == (0, "sent cb_000000000001 to group:crew (@here, mentions @oc)\n", "")
    assert rows("SELECT handle FROM mentions ORDER BY handle") == [("oc",)]
    assert _receipts() == [("nanna", "none", None), ("oc", "idle", "pending")]


@pytest.mark.parametrize("bound_to", [None, "s1"])
def test_at_here_counts_verified_opencode_alongside_same_named_agent(
    cb: Callboard, ringing: FakeBellhop, bound_to: str | None
) -> None:
    _claim_opencode(cb, ringing)
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna,oc").code == 0
    other: dict[str, object] = {
        "session_id": "s1",
        "harness": "claude",
        "agent": OPENCODE_ROUTE,
        "reachable": True,
    }
    agents: list[dict[str, object]] = [
        {
            "agent": OPENCODE_ROUTE,
            "configured": True,
            "binding": (
                {"state": "live", "session_id": bound_to, "cause": "bind", "detail": None}
                if bound_to
                else None
            ),
        }
    ]
    _here_inventories(ringing, [_oc_session(), *([other] if bound_to else [])], agents)
    _opencode_send(ringing)
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result == (0, "sent cb_000000000001 to group:crew (@here, mentions @oc)\n", "")


@pytest.mark.parametrize("state", ["failed", "starting"])
def test_at_here_non_live_agent_binding_does_not_block_verified_opencode(
    cb: Callboard, ringing: FakeBellhop, state: str
) -> None:
    _claim_opencode(cb, ringing)
    assert cb("--as", "enki", "group", "create", "crew", "--members", "oc").code == 0
    _here_inventories(
        ringing,
        [_oc_session()],
        [
            {
                "agent": "helper",
                "configured": True,
                "binding": {"state": state, "session_id": OPENCODE_ROUTE},
            }
        ],
    )
    _opencode_send(ringing)
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result == (0, "sent cb_000000000001 to group:crew (@here, mentions @oc)\n", "")


@pytest.mark.parametrize(
    "warning",
    ["cannot start the drainer: sandbox", "stopped checking routes after 5s"],
)
def test_at_here_benign_session_warning_still_counts_verified_opencode(
    cb: Callboard, ringing: FakeBellhop, warning: str
) -> None:
    _claim_opencode(cb, ringing)
    assert cb("--as", "enki", "group", "create", "crew", "--members", "oc").code == 0
    _here_inventories(ringing, [_oc_session()], [], session_warnings=(warning,))
    _opencode_send(ringing)
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result.code == 0
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions @oc)\n"
    assert result.err == f"callboard: @here: {warning}\n"


def test_at_here_unverified_opencode_route_keeps_ordinary_matching(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    seed(("legacy", OPENCODE_ROUTE))
    assert cb("--as", "enki", "group", "create", "crew", "--members", "legacy").code == 0
    _here_inventories(
        ringing,
        [{"session_id": "s1", "harness": "claude", "agent": OPENCODE_ROUTE, "reachable": True}],
        [],
    )
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result == (0, "sent cb_000000000001 to group:crew (@here, mentions @legacy)\n", "")


@dataclass(frozen=True)
class _HereCase:
    sessions: tuple[dict[str, object], ...]
    agents: tuple[dict[str, object], ...] = ()
    session_warnings: tuple[str, ...] = ()
    agent_warnings: tuple[str, ...] = ()
    expected_err: str = ""


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _HereCase(
                (
                    _nanna_session(),
                    {
                        "session_id": "s1",
                        "harness": "claude",
                        "agent": OPENCODE_ROUTE,
                        "reachable": True,
                    },
                )
            ),
            id="same-string-session-agent",
        ),
        pytest.param(
            _HereCase(
                (
                    _nanna_session(),
                    {"session_id": "s1", "harness": "claude", "agent": None, "reachable": True},
                ),
                (
                    {
                        "agent": OPENCODE_ROUTE,
                        "configured": True,
                        "binding": {"state": "live", "session_id": "s1"},
                    },
                ),
            ),
            id="same-string-live-agent-alias",
        ),
        pytest.param(
            _HereCase((_nanna_session(), _oc_session(agent="helper"))),
            id="named-opencode-session",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session(agent=OPENCODE_ROUTE)),
                (
                    {
                        "agent": OPENCODE_ROUTE,
                        "configured": True,
                        "binding": {"state": "live", "session_id": OPENCODE_ROUTE},
                    },
                ),
            ),
            id="same-string-named-opencode",
        ),
        pytest.param(
            _HereCase((_nanna_session(), _oc_session(harness="claude"))),
            id="mismatched-harness",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session()),
                (
                    {
                        "agent": "helper",
                        "configured": False,
                        "binding": {"state": "live", "session_id": OPENCODE_ROUTE},
                    },
                ),
            ),
            id="live-agent-claim",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session(), _oc_session()),
                expected_err="callboard: @here: bellhop sessions returned duplicate session ids\n",
            ),
            id="duplicate-opencode-session-id",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _nanna_session(), _oc_session()),
                expected_err="callboard: @here: bellhop sessions returned duplicate session ids\n",
            ),
            id="duplicate-other-session-id",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session()),
                session_warnings=("incomplete snapshot",),
                expected_err="callboard: @here: incomplete snapshot\n",
            ),
            id="incomplete-sessions-warning",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session(include_agent=False)),
                expected_err="callboard: @here: bellhop sessions returned an invalid session\n",
            ),
            id="missing-agent-field",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session(agent=123)),
                expected_err="callboard: @here: bellhop sessions returned an invalid session\n",
            ),
            id="non-string-agent-field",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session(agent="")),
                expected_err="callboard: @here: bellhop sessions returned an invalid session\n",
            ),
            id="empty-agent-field",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session()),
                agent_warnings=("incomplete discovery",),
                expected_err=(
                    "callboard: @here: cannot list bellhop agents:"
                    " incomplete bellhop agents inventory; incomplete discovery\n"
                ),
            ),
            id="incomplete-agents-warning",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session()),
                (
                    {"agent": "dup", "configured": True, "binding": None},
                    {"agent": "dup", "configured": True, "binding": None},
                ),
                expected_err="callboard: @here: bellhop agents returned duplicate names\n",
            ),
            id="duplicate-agent-names",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session()),
                ({"agent": "ghost", "configured": False, "binding": None},),
                expected_err=(
                    "callboard: @here: bellhop agents returned an unconfigured agent"
                    " without a binding\n"
                ),
            ),
            id="unconfigured-unbound-agent",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session()),
                ({"agent": "helper", "configured": True, "binding": {"state": "starting"}},),
                expected_err=(
                    "callboard: @here: bellhop agents returned a binding without session_id\n"
                ),
            ),
            id="starting-missing-session-id",
        ),
        pytest.param(
            _HereCase(
                (_nanna_session(), _oc_session()),
                (
                    {
                        "agent": "helper",
                        "configured": True,
                        "binding": {"state": "starting", "session_id": ""},
                    },
                ),
                expected_err="callboard: @here: bellhop agents returned an invalid session\n",
            ),
            id="starting-empty-session-id",
        ),
    ],
)
def test_at_here_skips_exact_opencode_on_collision_mismatch_or_inconsistent_evidence(
    cb: Callboard, ringing: FakeBellhop, case: _HereCase
) -> None:
    _claim_opencode(cb, ringing)
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna,oc").code == 0
    _here_inventories(
        ringing,
        list(case.sessions),
        list(case.agents),
        session_warnings=case.session_warnings,
        agent_warnings=case.agent_warnings,
    )
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result.code == 0
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions @nanna)\n"
    assert rows("SELECT handle FROM mentions ORDER BY handle") == [("nanna",)]
    assert _receipts() == [("nanna", "idle", "pending"), ("oc", "none", None)]
    assert result.err == case.expected_err


def test_at_here_skips_exact_opencode_when_agents_inventory_fails_but_keeps_ordinary_route(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    _claim_opencode(cb, ringing)
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna,oc").code == 0
    ringing.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [_nanna_session(), _oc_session()],
        },
    )
    ringing.respond("agents", BELLHOP_ERROR)
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result.code == 0
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions @nanna)\n"
    assert result.err == "callboard: @here: cannot list bellhop agents: bellhop agents: boom\n"
    assert _receipts() == [("nanna", "idle", "pending"), ("oc", "none", None)]


@pytest.mark.parametrize("failing", ["sessions", "agents"])
def test_at_here_skips_exact_opencode_on_nonzero_exit_despite_ok_status(
    cb: Callboard, ringing: FakeBellhop, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    _claim_opencode(cb, ringing)
    seed(("lex", "scribe"))
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna,lex,oc").code == 0
    _here_inventories(
        ringing,
        [
            _nanna_session(),
            {"session_id": "s-lex", "harness": "claude", "agent": None, "reachable": True},
            _oc_session(),
        ],
        [
            {
                "agent": "scribe",
                "configured": False,
                "binding": {
                    "state": "live",
                    "session_id": "s-lex",
                    "cause": "bind",
                    "detail": None,
                },
            }
        ],
    )
    monkeypatch.setenv(f"FAKE_BELLHOP_{failing.upper()}_EXIT", "1")
    result = cb("--as", "enki", "group", "send", "crew", "@here ping")
    assert result.code == 0
    assert result.out == "sent cb_000000000001 to group:crew (@here, mentions @lex, @nanna)\n"
    assert result.err == (f"callboard: @here: bellhop {failing} exited 1 despite an ok response\n")
    assert _receipts() == [
        ("lex", "idle", "pending"),
        ("nanna", "idle", "pending"),
        ("oc", "none", None),
    ]


def test_at_here_legacy_sessions_fallback_verifies_exact_opencode_when_clean_and_skips_when_dirty(
    cb: Callboard, ringing: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim_opencode(cb, ringing)
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna,oc").code == 0
    monkeypatch.setenv("FAKE_BELLHOP_LEGACY_SESSIONS", "1")
    _here_inventories(ringing, [_oc_session()], [])
    _opencode_send(ringing)
    clean = cb("--as", "enki", "group", "send", "crew", "@here clean legacy")
    assert clean == (0, "sent cb_000000000001 to group:crew (@here, mentions @oc)\n", "")
    assert _session_calls(ringing) == [
        ["sessions", "--json", "--no-probe"],
        ["sessions", "--json"],
    ]

    _here_inventories(
        ringing,
        [_nanna_session(), _oc_session()],
        [],
        session_warnings=("incomplete snapshot",),
    )
    ringing.replay("send", "send-confirmed.json")
    dirty = cb("--as", "enki", "group", "send", "crew", "@here dirty legacy")
    assert dirty == (
        0,
        "sent cb_000000000002 to group:crew (@here, mentions @nanna)\n",
        "callboard: @here: unfiltered bellhop sessions: incomplete snapshot\n",
    )


@pytest.mark.usefixtures("crew")
def test_broadcasts_respect_a_muted_member(cb: Callboard) -> None:
    assert cb("--as", "utu", "attention", "group:crew", "mute").code == 0
    assert cb("--as", "enki", "group", "send", "crew", "@all look").code == 0
    assert _receipts() == [("nanna", "idle", "pending"), ("utu", "none", None)]


def test_at_all_mentions_a_human_member_without_a_ring(cb: Callboard, ops: None) -> None:
    assert cb("--as", "enki", "group", "send", "ops", "@all hi").out == (
        "sent cb_000000000001 to group:ops (@all, mentions @nanna, @niels)\n"
    )
    assert _receipts() == [("nanna", "idle", "pending"), ("niels", "none", None)]
    assert cb("--as", "niels", "inbox") == (0, "group:ops  1 unread, 1 mention\n", "")


def test_a_group_whose_last_member_leaves_is_gone_and_its_name_is_free(
    cb: Callboard, tmp_path: Path
) -> None:
    note = tmp_path / "note.txt"
    note.write_text("kept elsewhere\n")
    assert cb("--as", "enki", "group", "create", "solo", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "solo", "@nanna hi", "--attach", str(note)).code == 0
    assert cb("--as", "enki", "group", "remove", "solo", "nanna").code == 0
    assert cb("--as", "enki", "group", "remove", "solo", "enki") == (
        0,
        "removed enki from group:solo\ngroup:solo had no members left and is gone; its name is free\n",
        "",
    )
    assert rows("SELECT count(*) FROM messages WHERE conversation_id = 'group:solo'") == [(0,)]
    assert rows("SELECT count(*) FROM attachments") == [(0,)]
    assert cb("--as", "utu", "group", "create", "solo", "--members", "niels") == (
        0,
        "created group:solo (members: niels, utu)\n",
        "",
    )


def test_group_changes_print_json(cb: Callboard) -> None:
    ok = {"schema_version": 1, "status": "ok", "warnings": []}
    group = {"conversation": "group:ops", "handle": "utu"}
    created = cb("--as", "enki", "group", "create", "ops", "--members", "nanna", "--json").json()
    assert created == {
        **ok,
        "conversation": "group:ops",
        "name": "ops",
        "project": None,
        "description": None,
        "open": False,
        "members": ["enki", "nanna"],
    }
    added = cb("--as", "enki", "group", "add", "ops", "utu", "--json").json()
    assert added == {**ok, **group, "added": True}
    again = cb("--as", "enki", "group", "add", "ops", "utu", "--json").json()
    assert again == {**ok, **group, "added": False}
    removed = cb("--as", "enki", "group", "remove", "ops", "utu", "--json").json()
    assert removed == {**ok, **group, "group_deleted": False}


def test_an_open_group_needs_no_members_and_says_it_is_open(cb: Callboard) -> None:
    result = cb("--as", "enki", "group", "create", "bellhop", "--open")
    assert result == (0, "created group:bellhop (open; members: enki)\n", "")
    payload = cb("--as", "enki", "group", "create", "ops", "--open", "--members", "nanna", "--json")
    assert payload.json() == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "conversation": "group:ops",
        "name": "ops",
        "project": None,
        "description": None,
        "open": True,
        "members": ["enki", "nanna"],
    }


def test_a_group_without_members_or_open_is_a_usage_error(cb: Callboard) -> None:
    result = cb("--as", "enki", "group", "create", "ops")
    assert result == (2, "", "callboard: group create needs --members or --open\n")
    assert rows("SELECT count(*) FROM conversations") == [(0,)]


def test_anyone_who_joined_callboard_can_join_an_open_group_and_post(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "bellhop", "--open").code == 0
    assert cb("--as", "utu", "group", "join", "bellhop") == (0, "joined group:bellhop\n", "")
    assert rows("SELECT handle FROM members ORDER BY handle") == [("enki",), ("utu",)]
    assert cb("--as", "utu", "group", "send", "bellhop", "starting the parser fix").code == 0
    assert cb("--as", "utu", "group", "join", "bellhop", "--json").json() == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "conversation": "group:bellhop",
        "handle": "utu",
        "joined": False,
    }


def test_joining_a_closed_group_is_refused_and_names_the_way_in(cb: Callboard, ops: None) -> None:
    result = cb("--as", "utu", "group", "join", "ops", "--json")
    assert (result.code, result.json()["error"]) == (
        1,
        {
            "code": "group_closed",
            "message": "group:ops is not open; ask a member to run: callboard group add ops utu",
        },
    )
    assert rows("SELECT handle FROM members ORDER BY handle") == [
        ("enki",),
        ("nanna",),
        ("niels",),
    ]


def test_a_member_of_a_closed_group_is_told_it_is_already_in(cb: Callboard, ops: None) -> None:
    assert cb("--as", "nanna", "group", "join", "ops") == (0, "nanna is already in group:ops\n", "")


def test_joining_a_group_that_does_not_exist_is_not_found(cb: Callboard) -> None:
    result = cb("--as", "utu", "group", "join", "ghost", "--json")
    assert (result.code, result.json()["error"]) == (
        3,
        {"code": "conversation_not_found", "message": "no conversation group:ghost"},
    )


def test_a_session_that_has_not_joined_callboard_cannot_join_a_group(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "bellhop", "--open").code == 0
    result = cb("--as", "ghost", "group", "join", "bellhop")
    assert result == (
        3,
        "",
        "callboard: --as: no participant 'ghost'; run: callboard join ghost\n",
    )
    assert rows("SELECT handle FROM members") == [("enki",)]


def _listed(cb: Callboard, handle: str, *argv: str) -> list[tuple[str, bool, bool]]:
    result = cb("--as", handle, "group", "list", "--json", *argv)
    assert result.code == 0, result.err
    return [(g["id"], g["open"], g["joined"]) for g in result.json()["groups"]]


def _set(sql: str, *params: object) -> None:
    with closing(sqlite3.connect(store_path(os.environ))) as conn, conn:
        conn.execute(sql, params)


def test_an_open_group_is_discoverable_then_joinable(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "bellhop", "--open").code == 0
    assert _listed(cb, "utu") == [("group:bellhop", True, False)]
    assert cb("--as", "utu", "group", "list") == (
        0,
        "group:bellhop  open  not joined  -\n",
        "",
    )
    assert cb("--as", "utu", "group", "join", "bellhop").code == 0
    assert _listed(cb, "utu") == [("group:bellhop", True, True)]


def test_an_outsider_never_sees_a_closed_group_until_added(cb: Callboard, ops: None) -> None:
    assert _listed(cb, "utu") == []
    assert cb("--as", "utu", "group", "list") == (0, "no groups\n", "")
    assert cb("--as", "nanna", "group", "add", "ops", "utu").code == 0
    assert _listed(cb, "utu") == [("group:ops", False, True)]


def test_group_list_shows_no_messages_members_or_previews(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "bellhop", "--open", "--project", "p").code == 0
    assert cb("--as", "enki", "group", "send", "bellhop", "secret plan").code == 0
    snapshot = "SELECT message_id, recipient, read_at, ping_state FROM receipts ORDER BY 1, 2"
    before, calls = rows(snapshot), len(ringing.calls())
    result = cb("--as", "utu", "group", "list", "--json")
    assert result.json()["groups"] == [
        {
            "id": "group:bellhop",
            "ref": "group:bellhop",
            "kind": "group",
            "name": "bellhop",
            "subject": None,
            "project": "p",
            "description": None,
            "archived": False,
            "attention": None,
            "open": True,
            "joined": False,
        }
    ]
    assert "secret plan" not in result.out
    assert (rows(snapshot), len(ringing.calls())) == (before, calls)


def test_group_list_filters_by_project_and_archive_state_in_name_order(cb: Callboard) -> None:
    for name, project in (("zeta", "a"), ("alpha", "b"), ("mid", "a")):
        assert cb("--as", "enki", "group", "create", name, "--open", "--project", project).code == 0
    assert [g[0] for g in _listed(cb, "enki")] == ["group:alpha", "group:mid", "group:zeta"]
    assert [g[0] for g in _listed(cb, "enki", "--project", "a")] == ["group:mid", "group:zeta"]
    assert _listed(cb, "enki", "--project", "none") == []
    assert cb("--as", "niels", "archive", "group:mid").code == 0
    assert [g[0] for g in _listed(cb, "enki")] == ["group:alpha", "group:zeta"]
    assert [g[0] for g in _listed(cb, "enki", "--include-archived")] == [
        "group:alpha",
        "group:mid",
        "group:zeta",
    ]
    text = cb("--as", "enki", "group", "list", "--include-archived", "--project", "a")
    assert text.out == (
        "group:mid (archived)  open  joined  a\ngroup:zeta            open  joined  a\n"
    )


def test_a_removed_member_stops_seeing_a_closed_group_even_when_archived(
    cb: Callboard, ops: None
) -> None:
    assert cb("--as", "nanna", "group", "remove", "ops", "niels").code == 0
    assert cb("--as", "niels", "archive", "group:ops").code == 0
    assert _listed(cb, "niels", "--include-archived") == []
    assert _listed(cb, "nanna", "--include-archived") == [("group:ops", False, True)]


def test_an_archived_open_group_shows_to_a_non_member_only_when_asked(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "bellhop", "--open").code == 0
    assert cb("--as", "niels", "archive", "group:bellhop").code == 0
    assert _listed(cb, "utu") == []
    assert _listed(cb, "utu", "--include-archived") == [("group:bellhop", True, False)]


def test_group_list_does_not_show_a_flagged_subject(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "bellhop", "--open").code == 0
    _set("UPDATE conversations SET subject = 'secret plan', subject_flagged = 1")
    result = cb("--as", "utu", "group", "list", "--json")
    assert [(g["subject"], g["subject_flagged"]) for g in result.json()["groups"]] == [(None, True)]
    assert "secret plan" not in result.out


@contextmanager
def _store() -> Iterator[sqlite3.Connection]:
    with closing(open_store(store_path(os.environ))) as conn:
        yield conn


def _refused(code: str, message: str) -> pytest.RaisesExc[CallboardError]:
    return pytest.raises(CallboardError, match=f"^{message}$", check=lambda e: e.code == code)


@pytest.fixture
def busy(cb: Callboard, ops: None, tmp_path: Path) -> None:
    note = tmp_path / "note.txt"
    note.write_text("notes\n")
    assert (
        cb("--as", "enki", "group", "send", "ops", "@nanna look", "--attach", str(note)).code == 0
    )
    sent = cb("--as", "nanna", "group", "send", "ops", "ok", "--reply-to", "cb_000000000001")
    assert sent.code == 0
    _set(
        "INSERT INTO screening_audit (attempt_id, conversation_id, sender, recipients, created_at,"
        " action) VALUES ('cb_audit', 'group:ops', 'enki', '[]', ?, 'reject')",
        CLOCK,
    )
    _set("UPDATE conversations SET open = 1, archived = 1, project = 'bellhop'")
    with _store() as conn:
        set_attention(conn, "group:ops", "nanna", "mute")
        describe_group(conn, "group:ops", "enki", "daily standup")


STATE = (
    "SELECT * FROM conversations ORDER BY id",
    "SELECT * FROM members ORDER BY conversation_id, handle",
    "SELECT * FROM messages ORDER BY seq",
    "SELECT * FROM receipts ORDER BY message_id, recipient",
    "SELECT * FROM mentions ORDER BY message_id, handle",
    "SELECT * FROM attachments ORDER BY id",
)


def _state() -> list[list[tuple[object, ...]]]:
    return [rows(sql) for sql in STATE]


def _renamed(state: list[list[tuple[object, ...]]], names: dict[object, object]) -> object:
    return [[tuple(names.get(value, value) for value in row) for row in table] for table in state]


@pytest.mark.usefixtures("busy")
def test_rename_moves_every_row_and_keeps_ids_seq_and_attention() -> None:
    before = _state()
    with _store() as conn:
        assert (
            rename_group(conn, "group:ops", "nanna", "standup").conversation_id == "group:standup"
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert canonical_id(conn, "group:ops") == "group:standup"
        assert group_id(conn, "ops") == "group:standup"
        assert attention_of(conn, "group:standup", ["nanna", "enki"]) == {
            "nanna": "mute",
            "enki": None,
        }
    assert _state() == _renamed(before, {"group:ops": "group:standup", "ops": "standup"})
    assert rows("SELECT open, archived, project, description FROM conversations") == [
        (1, 1, "bellhop", "daily standup")
    ]
    assert rows("SELECT alias, conversation_id FROM conversation_aliases") == [
        ("group:ops", "group:standup")
    ]
    assert rows("SELECT attempt_id, conversation_id FROM screening_audit") == [
        ("cb_audit", "group:ops")
    ]


@pytest.mark.usefixtures("ops")
def test_a_rename_chain_resolves_every_former_name_and_can_go_back() -> None:
    with _store() as conn:
        assert rename_group(conn, "group:ops", "enki", "b").conversation_id == "group:b"
        assert rename_group(conn, "group:ops", "nanna", "c").conversation_id == "group:c"
        assert [canonical_id(conn, ref) for ref in ("group:ops", "group:b")] == ["group:c"] * 2
        assert aliases_of(conn, ["group:c", "group:none"]) == {
            "group:c": ("group:b", "group:ops"),
            "group:none": (),
        }
        assert rename_group(conn, "group:b", "niels", "ops").conversation_id == "group:ops"
        assert aliases_of(conn, ["group:ops"]) == {"group:ops": ("group:b", "group:c")}
        assert canonical_id(conn, "group:c") == "group:ops"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert rows("SELECT id, name FROM conversations") == [("group:ops", "ops")]


@pytest.mark.usefixtures("ops")
def test_a_rename_onto_a_taken_or_reserved_name_or_by_an_outsider_is_refused(
    cb: Callboard,
) -> None:
    assert cb("--as", "utu", "group", "create", "dev", "--open").code == 0
    with _store() as conn:
        with _refused("group_exists", "group:dev already exists"):
            rename_group(conn, "group:ops", "enki", "dev")
        with _refused("conversation_not_found", "no conversation group:ops"):
            rename_group(conn, "group:ops", "utu", "ops2")
        with _refused("not_a_member", "'enki' is not a member of group:dev"):
            rename_group(conn, "group:dev", "enki", "dev2")
        assert rename_group(conn, "group:ops", "enki", "ops2").conversation_id == "group:ops2"
        with _refused("group_exists", "name 'ops' belongs to a renamed group; choose another name"):
            rename_group(conn, "group:dev", "utu", "ops")
    assert rows("SELECT id FROM conversations ORDER BY id") == [("group:dev",), ("group:ops2",)]


@pytest.mark.usefixtures("ops")
def test_create_with_a_former_name_is_refused_without_naming_the_group(cb: Callboard) -> None:
    with _store() as conn:
        rename_group(conn, "group:ops", "enki", "secret")
    result = cb("--as", "utu", "group", "create", "ops", "--members", "niels", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "group_exists")
    assert (
        result.json()["error"]["message"]
        == "name 'ops' belongs to a renamed group; choose another name"
    )


@pytest.mark.usefixtures("ops")
def test_a_description_is_stripped_cleared_and_limited() -> None:
    with _store() as conn:
        describe_group(conn, "group:ops", "nanna", "  standup notes \n")
        assert rows("SELECT description FROM conversations") == [("standup notes",)]
        found = conversation(conn, "group:ops")
        assert found is not None
        assert found.description == "standup notes"
        describe_group(conn, "group:ops", "nanna", "  ")
        assert rows("SELECT description FROM conversations") == [(None,)]
        limit = "x" * DESCRIPTION_LIMIT
        describe_group(conn, "group:ops", "nanna", f" {limit} ")
        with _refused("usage", "description is 1001 characters; the limit is 1000"):
            describe_group(conn, "group:ops", "nanna", f"{limit}y")
    assert rows("SELECT description FROM conversations") == [(limit,)]


def test_the_last_member_leaving_deletes_the_group_and_frees_its_name(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "solo", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "solo", "hello").code == 0
    assert cb("--as", "nanna", "group", "leave", "solo") == (0, "left group:solo\n", "")
    again = cb("--as", "nanna", "group", "leave", "solo")
    assert (again.code, again.err) == (3, "callboard: 'nanna' is not a member of group:solo\n")
    assert cb("--as", "enki", "group", "leave", "solo", "--json").json() == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "conversation": "group:solo",
        "handle": "enki",
        "group_deleted": True,
    }
    assert rows("SELECT count(*) FROM conversations") == [(0,)]
    assert rows("SELECT count(*) FROM messages") == [(0,)]
    assert cb("--as", "utu", "group", "create", "solo", "--open").code == 0


@pytest.mark.usefixtures("busy")
def test_delete_group_removes_everything_but_the_audit_trail(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "elsewhere").code == 0
    with _store() as conn:
        rename_group(conn, "group:ops", "enki", "standup")
        assert delete_group(conn, "group:ops") == DeletedGroup("group:standup", 2)
        with _refused("conversation_not_found", "no conversation group:ops"):
            delete_group(conn, "group:ops")
    assert rows("SELECT id FROM conversations") == [("dm:enki:nanna",)]
    assert rows("SELECT conversation_id, count(*) FROM members GROUP BY 1") == [
        ("dm:enki:nanna", 2)
    ]
    assert rows("SELECT body FROM messages") == [("elsewhere",)]
    assert rows("SELECT recipient FROM receipts") == [("nanna",)]
    assert rows("SELECT count(*) FROM mentions") == [(0,)]
    assert rows("SELECT count(*) FROM attachments") == [(0,)]
    assert rows("SELECT count(*) FROM conversation_aliases") == [(0,)]
    assert rows("SELECT attempt_id, conversation_id FROM screening_audit") == [
        ("cb_audit", "group:ops")
    ]


def test_group_info_shows_members_only_to_members(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "open", "--open", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "create", "shut", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "open", "hello").code == 0
    with _store() as conn:
        rename_group(conn, "group:open", "enki", "lobby")
        member = group_info(conn, "group:open", "nanna")
        outsider = group_info(conn, "group:lobby", "utu")
        with _refused("conversation_not_found", "no conversation group:shut"):
            group_info(conn, "group:shut", "utu")
    lobby = outsider.conversation
    assert (lobby.id, lobby.name, lobby.created_by) == ("group:lobby", "lobby", "enki")
    assert member == GroupInfo(lobby, True, True, ("enki", "nanna"), ("group:open",), 1, "mentions")
    assert outsider == GroupInfo(lobby, True, False, None, ("group:open",), 1, None)


@pytest.mark.usefixtures("ops")
def test_attention_stores_only_a_level_that_differs_from_the_default(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "hi").code == 0
    with _store() as conn:
        set_attention(conn, "group:ops", "nanna", "mentions")
        set_attention(conn, "dm:enki:nanna", "nanna", "all")
        assert rows("SELECT count(*) FROM members WHERE attention IS NOT NULL") == [(0,)]
        set_attention(conn, "group:ops", "nanna", "mute")
        set_attention(conn, "dm:enki:nanna", "nanna", "mentions")
        assert add_member(conn, "ops", "enki", "nanna", CLOCK) is False
        assert attention_of(conn, "group:ops", ["nanna", "niels", "utu"]) == {
            "nanna": "mute",
            "niels": None,
            "utu": None,
        }
        settings = attention_settings(conn, "nanna")
        with _refused("not_a_member", "'utu' is not a member of group:ops"):
            set_attention(conn, "group:ops", "utu", "mute")
    assert [(found.id, level) for found, level in settings] == [
        ("dm:enki:nanna", "mentions"),
        ("group:ops", "mute"),
    ]


@pytest.mark.usefixtures("ops")
def test_every_write_follows_a_former_name_to_the_renamed_group(cb: Callboard) -> None:
    with _store() as conn:
        rename_group(conn, "group:ops", "enki", "standup")
    assert cb("--as", "enki", "group", "add", "ops", "utu").out == "added utu to group:standup\n"
    sent = cb("--as", "enki", "group", "send", "ops", "hello @nanna", "--json").json()["message"]
    assert sent["conversation"] == "group:standup"
    with _store() as conn:
        describe_group(conn, "group:ops", "enki", "daily")
        set_attention(conn, "group:ops", "nanna", "mute")
        conversation_, unread, _ = read_conversation(conn, "group:ops", "nanna", CLOCK, peek=False)
        assert (conversation_.id, [item.id for item in unread]) == ("group:standup", [sent["id"]])
    removed = cb("--as", "enki", "group", "remove", "ops", "niels")
    assert removed.out == "removed niels from group:standup\n"
    assert cb("--as", "utu", "group", "leave", "ops").out == "left group:standup\n"
    assert rows("SELECT conversation_id, handle FROM members ORDER BY handle") == [
        ("group:standup", "enki"),
        ("group:standup", "nanna"),
    ]
    assert rows("SELECT description FROM conversations") == [("daily",)]
    assert rows("SELECT attention FROM members WHERE handle = 'nanna'") == [("mute",)]


def test_joining_through_a_former_name_follows_the_rename(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "lobby", "--open").code == 0
    with _store() as conn:
        rename_group(conn, "group:lobby", "enki", "hall")
    assert cb("--as", "utu", "group", "join", "lobby").out == "joined group:hall\n"
    assert cb("--as", "utu", "group", "join", "lobby").out == "utu is already in group:hall\n"
    assert rows("SELECT conversation_id, handle FROM members ORDER BY handle") == [
        ("group:hall", "enki"),
        ("group:hall", "utu"),
    ]


@pytest.mark.usefixtures("ops")
def test_a_former_name_never_tells_an_outsider_the_new_name(cb: Callboard) -> None:
    with _store() as conn:
        rename_group(conn, "group:ops", "enki", "secret")
        hidden_calls: list[Callable[[], object]] = [
            lambda: group_info(conn, "group:ops", "utu"),
            lambda: rename_group(conn, "group:ops", "utu", "other"),
            lambda: describe_group(conn, "group:ops", "utu", "x"),
        ]
        for call in hidden_calls:
            with _refused("conversation_not_found", "no conversation group:ops"):
                call()
        with _refused("not_a_member", "'utu' is not a member of group:ops"):
            set_attention(conn, "group:ops", "utu", "mute")
    for command in (
        ("join", "ops"),
        ("leave", "ops"),
        ("add", "ops", "niels"),
        ("remove", "ops", "niels"),
        ("send", "ops", "hello"),
    ):
        refused = cb("--as", "utu", "group", *command)
        assert (refused.code, refused.err) == (3, "callboard: no conversation group:ops\n")


@pytest.mark.usefixtures("ops")
def test_removing_a_non_member_through_a_former_name_names_the_current_name(
    cb: Callboard,
) -> None:
    with _store() as conn:
        rename_group(conn, "group:ops", "enki", "secret")
    refused = cb("--as", "enki", "group", "remove", "ops", "utu")
    assert (refused.code, refused.err) == (3, "callboard: 'utu' is not a member of group:secret\n")


@pytest.mark.usefixtures("ops")
def test_renaming_a_group_to_its_current_name_changes_nothing() -> None:
    with _store() as conn:
        assert rename_group(conn, "group:ops", "enki", "ops").conversation_id == "group:ops"
    assert rows("SELECT count(*) FROM conversation_aliases") == [(0,)]


def _text(lines: list[str]) -> str:
    return "".join(f"{line}\n" for line in lines)


def test_group_info_shows_each_field_by_visibility(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "lobby", "--open", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "create", "shut", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "lobby", "hello").code == 0
    assert cb("--as", "enki", "group", "describe", "lobby", "where\tteams meet").code == 0
    assert cb("--as", "enki", "group", "rename", "lobby", "hall").code == 0
    head = ["name: hall", "description: where\\tteams meet", "project: -", "open"]
    created = f"created by enki at {CLOCK}"
    tail = ["former names: group:lobby", "messages: 1"]
    member_lines = [*head, created, "members: enki, nanna", *tail, "attention: mentions"]
    assert cb("--as", "nanna", "group", "info", "lobby") == (0, _text(member_lines), "")
    outsider_lines = [*head, created, "members: join to see", *tail]
    assert cb("--as", "utu", "group", "info", "hall") == (0, _text(outsider_lines), "")
    outsider = cb("--as", "utu", "group", "info", "lobby", "--json").json()["group"]
    assert outsider == {
        "conversation": "group:hall",
        "name": "hall",
        "description": "where\tteams meet",
        "project": None,
        "open": True,
        "joined": False,
        "created_by": "enki",
        "created_at": CLOCK,
        "archived": False,
        "members": None,
        "aliases": ["group:lobby"],
        "messages": 1,
        "attention": None,
    }
    member = cb("--as", "enki", "group", "info", "hall", "--json").json()["group"]
    assert (member["members"], member["joined"], member["attention"]) == (
        ["enki", "nanna"],
        True,
        "mentions",
    )
    assert cb("--as", "utu", "group", "info", "shut") == (
        3,
        "",
        "callboard: no conversation group:shut\n",
    )


def test_group_info_shows_a_members_own_attention_level(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna").code == 0
    assert cb("--as", "nanna", "attention", "group:crew", "mute").code == 0
    text = cb("--as", "nanna", "group", "info", "crew").out.splitlines()
    member = cb("--as", "nanna", "group", "info", "crew", "--json").json()["group"]
    other = cb("--as", "enki", "group", "info", "crew", "--json").json()["group"]
    assert (text[-1], member["attention"], other["attention"]) == (
        "attention: mute",
        "mute",
        "mentions",
    )


def test_a_renamed_group_answers_to_its_former_name_everywhere(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,niels").code == 0
    renamed = cb("--as", "nanna", "group", "rename", "ops", "standup", "--json").json()
    assert {key: renamed[key] for key in ("conversation", "previous", "aliases")} == {
        "conversation": "group:standup",
        "previous": "group:ops",
        "aliases": ["group:ops"],
    }
    assert cb("--as", "nanna", "group", "rename", "ops", "daily") == (
        0,
        "renamed group:standup to group:daily; group:standup still resolves\n",
        "",
    )
    assert cb("--as", "nanna", "group", "rename", "standup", "daily") == (
        0,
        "group:daily already has that name\n",
        "",
    )
    assert cb("--as", "enki", "group", "send", "ops", "@nanna hi") == (
        0,
        "sent cb_000000000001 to group:daily (mentions @nanna)\n",
        "",
    )
    reply = cb("--as", "niels", "group", "send", "standup", "ok", "--reply-to", "cb_000000000001")
    assert reply.code == 0
    history = cb("--as", "nanna", "history", "group:ops", "--json").json()
    assert (history["ref"], [item["id"] for item in history["messages"]]) == (
        "group:daily",
        ["cb_000000000001"],
    )
    read = cb("--as", "nanna", "read", "group:standup", "--json").json()
    assert (read["ref"], len(read["messages"]), len(read["threads"])) == ("group:daily", 1, 1)
    thread = cb("--as", "nanna", "thread", "cb_000000000001", "--json").json()
    assert [item["id"] for item in thread["messages"]] == ["cb_000000000001", "cb_000000000002"]
    assert cb("--as", "enki", "group", "add", "ops", "utu") == (0, "added utu to group:daily\n", "")
    assert cb("--as", "utu", "group", "join", "standup") == (
        0,
        "utu is already in group:daily\n",
        "",
    )
    assert cb("--as", "utu", "group", "remove", "ops", "utu") == (
        0,
        "removed utu from group:daily\n",
        "",
    )
    assert rows("SELECT DISTINCT conversation_id FROM messages") == [("group:daily",)]


def test_a_former_name_does_not_reveal_a_closed_group_to_an_outsider(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "rename", "ops", "secret").code == 0
    hidden = "callboard: no conversation group:ops\n"
    assert cb("--as", "utu", "group", "rename", "ops", "mine") == (3, "", hidden)
    assert cb("--as", "utu", "group", "leave", "ops") == (3, "", hidden)
    assert cb("--as", "utu", "group", "describe", "ops", "mine") == (3, "", hidden)
    assert cb("--as", "utu", "group", "send", "ops", "hi") == (3, "", hidden)
    assert cb("--as", "utu", "history", "group:ops") == (
        3,
        "",
        "callboard: 'utu' is not a member of group:ops\n",
    )


def test_a_renamed_group_name_cannot_be_invalid_or_taken(cb: Callboard, ops: None) -> None:
    assert cb("--as", "enki", "group", "create", "dev", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "rename", "ops", "Dev").code == 2
    assert cb("--as", "enki", "group", "rename", "ops", "dev") == (
        1,
        "",
        "callboard: group:dev already exists\n",
    )


def test_group_describe_sets_clears_and_lists_a_description(cb: Callboard, ops: None) -> None:
    long = "a standing meeting for " + "x" * 60
    assert cb("--as", "nanna", "group", "describe", "ops", f"  {long}\n") == (
        0,
        f"described group:ops: {long}\n",
        "",
    )
    shown = long[:59] + "…"
    assert cb("--as", "niels", "group", "list").out == (f"group:ops  closed  joined  -  {shown}\n")
    assert cb("--as", "niels", "conversations").out == f"group:ops  group  {shown}\n"
    listed = cb("--as", "niels", "conversations", "--json").json()["conversations"]
    assert [item["description"] for item in listed] == [long]
    grouped = cb("--as", "niels", "group", "list", "--json").json()["groups"]
    assert [item["description"] for item in grouped] == [long]
    cleared = cb("--as", "nanna", "group", "describe", "ops", "", "--json").json()
    assert (cleared["conversation"], cleared["description"]) == ("group:ops", None)
    assert cb("--as", "niels", "group", "list").out == "group:ops  closed  joined  -\n"


def test_group_create_takes_a_description(cb: Callboard) -> None:
    created = cb(
        "--as", "enki", "group", "create", "ops", "--open", "--description", " daily ", "--json"
    ).json()
    assert (created["conversation"], created["description"]) == ("group:ops", "daily")
    assert rows("SELECT description FROM conversations") == [("daily",)]


def test_group_leave_prints_what_happened(cb: Callboard, ops: None) -> None:
    assert cb("--as", "niels", "group", "leave", "ops") == (0, "left group:ops\n", "")
    left = cb("--as", "nanna", "group", "leave", "ops", "--json").json()
    assert {key: left[key] for key in ("conversation", "handle", "group_deleted")} == {
        "conversation": "group:ops",
        "handle": "nanna",
        "group_deleted": False,
    }
    assert cb("--as", "enki", "group", "rename", "ops", "solo").code == 0
    assert cb("--as", "enki", "group", "leave", "ops") == (
        0,
        "left group:solo\ngroup:solo had no members left and is gone; its name is free\n",
        "",
    )
    assert rows("SELECT count(*) FROM conversation_aliases") == [(0,)]
    assert cb("--as", "enki", "group", "leave", "ops") == (
        3,
        "",
        "callboard: no conversation group:ops\n",
    )


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ("--as", "niels", "group", "remove", "ops", "nanna", "--force"),
            "--force deletes the whole group; it takes no HANDLE",
        ),
        (("group", "remove", "ops", "--force"), "--force needs --as HUMAN"),
        (
            ("--as", "enki", "group", "remove", "ops"),
            "group remove needs HANDLE, or --force to delete the group",
        ),
        (
            ("--as", "enki", "group", "remove", "ops", "--force"),
            "--as: 'enki' is an agent; group remove --force takes a human handle",
        ),
    ],
)
def test_forced_removal_needs_an_explicit_human_and_no_handle(
    cb: Callboard, ops: None, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...], message: str
) -> None:
    monkeypatch.setenv("CALLBOARD_AS", "niels")
    assert cb(*argv) == (2, "", f"callboard: {message}\n")
    assert rows("SELECT count(*) FROM members") == [(3,)]


def test_a_human_force_deletes_a_group_with_members(cb: Callboard, ops: None) -> None:
    assert cb("--as", "enki", "group", "send", "ops", "one").code == 0
    assert cb("--as", "enki", "group", "send", "ops", "two").code == 0
    assert cb("--as", "enki", "group", "rename", "ops", "standup").code == 0
    assert cb("--as", "niels", "group", "remove", "ops", "--force") == (
        0,
        "deleted group:standup and its 2 messages\n",
        "",
    )
    assert rows("SELECT count(*) FROM conversations") == [(0,)]
    assert rows("SELECT count(*) FROM members") == [(0,)]
    assert rows("SELECT count(*) FROM conversation_aliases") == [(0,)]
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "ops", "only").code == 0
    deleted = cb("--as", "utu", "group", "remove", "ops", "--force", "--as", "niels", "--json")
    assert {key: deleted.json()[key] for key in ("conversation", "group_deleted", "messages")} == {
        "conversation": "group:ops",
        "group_deleted": True,
        "messages": 1,
    }
    assert cb("group", "remove", "ops", "--force", "--as", "niels") == (
        3,
        "",
        "callboard: no conversation group:ops\n",
    )


def test_group_commands_refuse_a_name_that_leads_to_a_direct_chat(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "hi").code == 0
    _set("INSERT INTO conversation_aliases VALUES ('group:chat', 'dm:enki:nanna')")
    missing = "callboard: no conversation group:chat\n"
    assert cb("--as", "enki", "group", "info", "chat") == (3, "", missing)
    assert cb("--as", "enki", "group", "add", "chat", "utu") == (3, "", missing)
    assert cb("--as", "enki", "group", "remove", "chat", "nanna") == (3, "", missing)
    assert cb("group", "remove", "chat", "--force", "--as", "niels") == (3, "", missing)
    assert rows("SELECT count(*) FROM messages") == [(1,)]
    assert rows("SELECT handle FROM members ORDER BY handle") == [("enki",), ("nanna",)]


@pytest.fixture
def crew(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "crew", "--members", "nanna,utu").code == 0


@pytest.mark.usefixtures("crew")
def test_a_group_under_all_rings_an_unmentioned_member_at_idle(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention", "group:crew", "all") == (
        0,
        "attention for group:crew: all\n",
        "",
    )
    assert cb("--as", "enki", "group", "send", "crew", "status update").code == 0
    assert _receipts() == [("nanna", "idle", "pending"), ("utu", "none", None)]


@pytest.mark.usefixtures("crew")
def test_group_now_under_mute_rings_only_the_mentioned_member(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention", "group:crew", "mute").code == 0
    assert cb("--as", "utu", "attention", "group:crew", "mute").code == 0
    assert cb("--as", "enki", "group", "send", "crew", "@nanna now", "--now").code == 0
    assert _receipts() == [("nanna", "now", "pending"), ("utu", "none", None)]


@pytest.mark.usefixtures("crew")
def test_group_mute_silences_a_plain_mention(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention", "group:crew", "mute").code == 0
    assert cb("--as", "enki", "group", "send", "crew", "@nanna @utu look").code == 0
    assert _receipts() == [("nanna", "none", None), ("utu", "idle", "pending")]


@pytest.mark.usefixtures("crew")
def test_setting_the_default_level_stores_null_and_says_default(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention", "group:crew", "mute").code == 0
    result = cb("--as", "nanna", "attention", "group:crew", "mentions", "--json")
    assert {key: result.json()[key] for key in ("ref", "conversation_id", "level", "default")} == {
        "ref": "group:crew",
        "conversation_id": "group:crew",
        "level": "mentions",
        "default": True,
    }
    assert rows("SELECT handle, attention FROM members WHERE handle = 'nanna'") == [("nanna", None)]
    assert cb("--as", "nanna", "attention", "group:crew") == (
        0,
        "attention for group:crew: mentions (default)\n",
        "",
    )


def test_leaving_and_rejoining_resets_the_level(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "lobby", "--open").code == 0
    assert cb("--as", "utu", "group", "join", "lobby").code == 0
    assert cb("--as", "utu", "attention", "group:lobby", "mute").code == 0
    assert cb("--as", "utu", "group", "leave", "lobby").code == 0
    assert cb("--as", "utu", "group", "join", "lobby").code == 0
    assert cb("--as", "utu", "attention", "group:lobby").out == (
        "attention for group:lobby: mentions (default)\n"
    )


@pytest.mark.usefixtures("crew")
def test_a_rename_carries_the_level_and_the_old_name_still_sets_it(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention", "group:crew", "all").code == 0
    assert cb("--as", "enki", "group", "rename", "crew", "team").code == 0
    assert cb("--as", "nanna", "attention", "group:team").out == "attention for group:team: all\n"
    assert cb("--as", "nanna", "attention", "group:crew", "mute").out == (
        "attention for group:team: mute\n"
    )


@pytest.mark.usefixtures("crew")
def test_attention_through_a_former_name_never_tells_an_outsider_the_new_name(
    cb: Callboard,
) -> None:
    assert cb("--as", "enki", "group", "rename", "crew", "secret").code == 0
    for argv in (["group:crew", "mute"], ["group:crew"]):
        assert cb("--as", "niels", "attention", *argv) == (
            3,
            "",
            "callboard: 'niels' is not a member of group:crew\n",
        )


@pytest.mark.usefixtures("ops", "crew")
def test_attention_alone_lists_only_explicit_settings(cb: Callboard) -> None:
    assert cb("--as", "nanna", "attention") == (
        0,
        "no attention settings; every conversation uses its default\n",
        "",
    )
    assert cb("--as", "enki", "dm", "nanna", "hi").code == 0
    assert cb("--as", "nanna", "attention", "group:crew", "all").code == 0
    assert cb("--as", "nanna", "attention", "@enki", "mute").code == 0
    assert cb("--as", "nanna", "attention", "group:ops", "mentions").code == 0
    assert cb("--as", "nanna", "attention") == (
        0,
        "@enki       mute\ngroup:crew  all\n",
        "",
    )
    assert cb("--as", "nanna", "attention", "--json").json()["settings"] == [
        {"ref": "@enki", "conversation_id": "dm:enki:nanna", "level": "mute"},
        {"ref": "group:crew", "conversation_id": "group:crew", "level": "all"},
    ]


@pytest.mark.usefixtures("crew")
def test_listings_show_the_callers_effective_level(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "lobby", "--open").code == 0
    assert cb("--as", "enki", "dm", "nanna", "hi").code == 0
    assert cb("--as", "nanna", "attention", "group:crew", "mute").code == 0
    groups = cb("--as", "nanna", "group", "list", "--json").json()["groups"]
    assert [(item["id"], item["attention"]) for item in groups] == [
        ("group:crew", "mute"),
        ("group:lobby", None),
    ]
    listed = cb("--as", "nanna", "conversations", "--json").json()["conversations"]
    assert [(item["id"], item["attention"]) for item in listed] == [
        ("dm:enki:nanna", "all"),
        ("group:crew", "mute"),
    ]


def test_group_rename_json_reports_previous_canonical_id_via_alias(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "rename", "ops", "standup").code == 0
    renamed = cb("--as", "enki", "group", "rename", "ops", "daily", "--json").json()
    assert {key: renamed[key] for key in ("conversation", "previous", "aliases")} == {
        "conversation": "group:daily",
        "previous": "group:standup",
        "aliases": ["group:ops", "group:standup"],
    }


def test_group_list_and_info_escape_project_in_text_only(cb: Callboard) -> None:
    raw_project = "alpha\nbeta\t\x1b[31m\u202e"
    escaped = r"alpha\nbeta\t\x1b[31m\u202e"
    assert (
        cb(
            "--as",
            "enki",
            "group",
            "create",
            "ops",
            "--open",
            "--project",
            raw_project,
            "--description",
            "line1\nline2",
        ).code
        == 0
    )
    assert cb("--as", "enki", "group", "create", "empty", "--open", "--project", "").code == 0
    assert cb("--as", "enki", "group", "create", "none", "--open").code == 0
    listed = cb("--as", "enki", "group", "list")
    assert listed == (
        0,
        _text(
            [
                "group:empty  open  joined  -",
                "group:none   open  joined  -",
                f"group:ops    open  joined  {escaped}  line1\\nline2",
            ]
        ),
        "",
    )
    info = cb("--as", "enki", "group", "info", "ops")
    assert info.code == 0
    assert f"project: {escaped}" in info.out.splitlines()
    for name in ("empty", "none"):
        blank_info = cb("--as", "enki", "group", "info", name)
        assert blank_info.code == 0
        assert "project: -" in blank_info.out.splitlines()
    by_id = {
        item["id"]: item["project"]
        for item in cb("--as", "enki", "group", "list", "--json").json()["groups"]
    }
    assert by_id == {"group:empty": "", "group:none": None, "group:ops": raw_project}
    assert cb("--as", "enki", "group", "info", "ops", "--json").json()["group"]["project"] == (
        raw_project
    )
    assert cb("--as", "enki", "group", "info", "empty", "--json").json()["group"]["project"] == ""
    assert cb("--as", "enki", "group", "info", "none", "--json").json()["group"]["project"] is None


def test_group_membership_and_force_delete_report_id_after_concurrent_rename(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_rename: list[tuple[str, str]] = []

    def rename_then_change(
        conn: sqlite3.Connection,
        request: MembershipRequest,
        federation: Federation | None,
    ) -> MembershipResult:
        if pending_rename:
            old_id, new_name = pending_rename.pop(0)
            with _store() as other:
                rename_group(other, old_id, "enki", new_name)
        return change_group(conn, request, federation)

    monkeypatch.setattr("callboard.cli.chat.change_group", rename_then_change)

    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    pending_rename.append(("group:ops", "standup"))
    added = cb("--as", "enki", "group", "add", "ops", "utu", "--json")
    assert added.code == 0
    assert added.json()["conversation"] == "group:standup"
    assert added.json()["added"] is True

    pending_rename.append(("group:standup", "daily"))
    removed = cb("--as", "enki", "group", "remove", "standup", "utu")
    assert removed == (0, "removed utu from group:daily\n", "")

    pending_rename.append(("group:daily", "team"))
    left = cb("--as", "nanna", "group", "leave", "daily", "--json")
    assert left.code == 0
    assert left.json()["conversation"] == "group:team"
    assert left.json()["group_deleted"] is False

    pending_rename.append(("group:team", "solo"))
    last_leave = cb("--as", "enki", "group", "leave", "team")
    assert last_leave == (
        0,
        "left group:solo\ngroup:solo had no members left and is gone; its name is free\n",
        "",
    )

    assert cb("--as", "enki", "group", "create", "lastrem", "--open").code == 0
    pending_rename.append(("group:lastrem", "lastrem-new"))
    last_remove = cb("--as", "enki", "group", "remove", "lastrem", "enki")
    assert last_remove == (
        0,
        _text(
            [
                "removed enki from group:lastrem-new",
                "group:lastrem-new had no members left and is gone; its name is free",
            ]
        ),
        "",
    )

    assert cb("--as", "enki", "group", "create", "lobby", "--open").code == 0
    pending_rename.append(("group:lobby", "hall"))
    joined = cb("--as", "utu", "group", "join", "lobby")
    assert joined == (0, "joined group:hall\n", "")

    pending_rename.append(("group:hall", "atrium"))
    repeat = cb("--as", "utu", "group", "join", "hall", "--json")
    assert repeat.code == 0
    assert (repeat.json()["conversation"], repeat.json()["joined"]) == ("group:atrium", False)

    assert cb("--as", "enki", "group", "create", "temp", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "temp", "bye").code == 0
    delete_renames = [("group:temp", "renamed"), ("group:temp2", "renamed2")]

    def rename_then_delete(conn: sqlite3.Connection, conversation_id: str) -> DeletedGroup:
        old_id, new_name = delete_renames.pop(0)
        with _store() as other:
            rename_group(other, old_id, "enki", new_name)
        return delete_group(conn, conversation_id)

    monkeypatch.setattr("callboard.cli.chat.delete_group", rename_then_delete)
    deleted = cb("group", "remove", "temp", "--force", "--as", "niels", "--json")
    assert deleted.code == 0
    assert {key: deleted.json()[key] for key in ("conversation", "group_deleted", "messages")} == {
        "conversation": "group:renamed",
        "group_deleted": True,
        "messages": 1,
    }
    assert cb("--as", "enki", "group", "create", "temp2", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "send", "temp2", "bye").code == 0
    deleted_text = cb("group", "remove", "temp2", "--force", "--as", "niels")
    assert deleted_text == (0, "deleted group:renamed2 and its 1 message\n", "")
