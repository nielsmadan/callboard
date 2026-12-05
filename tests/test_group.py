import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from callboard.mentions import mentioned
from callboard.paths import store_path
from helpers import NEXT_WEEK, Callboard, FakeBellhop, rows, seed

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
    assert cb("--as", "enki", "group", "send", "ops", "first note").code == 0
    assert cb("prune", clock=NEXT_WEEK).code == 0
    sent = cb("--as", "enki", "group", "send", "ops", "@nanna next note", "--json", clock=NEXT_WEEK)
    assert sent.code == 0
    assert [r["recipient"] for r in sent.json()["message"]["receipts"]] == ["niels"]

    bellhop_routes.replay("whoami", "whoami-no-agent.json")
    assert cb("join", "nanna", clock=NEXT_WEEK).code == 0
    assert cb("inbox", clock=NEXT_WEEK) == (0, "group:ops  1 unread\n", "")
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
            "archived": False,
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
