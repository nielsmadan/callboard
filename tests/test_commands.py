import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from callboard.bellhop_client import Caller
from callboard.cli.dispatch import run
from callboard.models import RosterEntry
from callboard.paths import config_path, store_path
from callboard.store import (
    MIGRATIONS,
    connect,
    join_participant,
    migrate,
    open_store,
    prune_candidates,
    prune_participants,
    record_agent_activity,
    replace_peer_snapshot,
    schema_version,
    write,
)
from helpers import (
    CLOCK,
    NEXT_WEEK,
    Callboard,
    FakeBellhop,
    archive_scenario,
    archived_state,
    history_rows,
    rows,
    runtime,
    seed,
)

ENKI_SESSION = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
UNNAMED_SESSION = "2e20ffff-0000-4000-8000-000000000002"


def _callboard(*argv: str) -> int:
    return run(list(argv), runtime())


def _rows() -> list[tuple[str, str, str | None, str]]:
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        return conn.execute(
            "SELECT handle, kind, route, created_at FROM participants ORDER BY handle"
        ).fetchall()


def test_join_routes_to_the_agent_name(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert capsys.readouterr() == ("joined as enki (route enki)\n", "")
    assert _rows() == [("enki", "agent", "enki", "2026-11-14T09:00:00Z")]


def test_join_without_an_agent_name_routes_to_the_session_id(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    assert _callboard("join", "reviewer") == 0
    assert capsys.readouterr().out == f"joined as reviewer (route {UNNAMED_SESSION})\n"
    assert _rows() == [("reviewer", "agent", UNNAMED_SESSION, "2026-11-14T09:00:00Z")]


def test_join_again_from_another_session_rebinds_and_says_so(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    bellhop.replay("whoami", "whoami-no-agent.json")
    capsys.readouterr()
    assert _callboard("join", "enki", "--replace-route", "enki") == 0
    assert capsys.readouterr() == (
        f"joined as enki (route {UNNAMED_SESSION})\n",
        f"callboard: rebound 'enki' from route enki to route {UNNAMED_SESSION}\n",
    )
    assert _rows() == [("enki", "agent", UNNAMED_SESSION, "2026-11-14T09:00:00Z")]


def test_a_new_session_joining_an_away_handle_ends_away_and_says_so(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert _callboard("--as", "enki", "away", "restarting") == 0
    bellhop.replay("whoami", "whoami-no-agent.json")
    capsys.readouterr()
    assert _callboard("join", "enki", "--replace-route", "enki", "--json") == 0
    assert json.loads(capsys.readouterr().out)["warnings"] == [
        f"rebound 'enki' from route enki to route {UNNAMED_SESSION}",
        "'enki' is no longer away",
    ]
    assert rows("SELECT count(*) FROM away") == [(0,)]


def test_join_again_from_the_same_session_is_quiet(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert _callboard("join", "enki") == 0
    assert capsys.readouterr() == ("joined as enki (route enki)\n" * 2, "")


def test_join_human_needs_no_session_and_has_no_route(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _callboard("join", "niels", "--human") == 0
    assert capsys.readouterr() == ("joined as niels (human, no route)\n", "")
    assert _rows() == [("niels", "human", None, "2026-11-14T09:00:00Z")]


def test_join_with_an_invalid_handle_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _callboard("join", "Enki") == 2
    assert capsys.readouterr().err.startswith("callboard: handle 'Enki' is not a valid handle; ")
    assert not store_path(os.environ).exists()


@pytest.mark.parametrize("handle", ["all", "here"])
def test_join_refuses_a_broadcast_word_as_a_new_handle(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str], handle: str
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    assert _callboard("join", handle) == 2
    assert capsys.readouterr().err == (
        f"callboard: handle '{handle}' is reserved for @{handle} mentions; pick another handle\n"
    )
    assert not store_path(os.environ).exists()


def test_a_participant_that_already_holds_a_broadcast_word_can_join_again(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(("all", "old-route"))
    bellhop.replay("whoami", "whoami-no-agent.json")
    assert _callboard("join", "all", "--replace-route", "old-route") == 0
    assert _rows() == [("all", "agent", UNNAMED_SESSION, "2026-11-14T09:00:00Z")]


def test_join_outside_a_session_fails_and_stores_nothing(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami-caller-unknown.json")
    assert _callboard("join", "enki") == 3
    assert capsys.readouterr().err == (
        "callboard: bellhop whoami: CODEX_THREAD_ID=not-live is not a live session hooklinesinker lists;"
        " if you are a person at a terminal, run: callboard join <handle> --human\n"
    )
    assert not store_path(os.environ).exists()


def test_join_with_an_unwritable_data_dir_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_home = tmp_path / "readonly-data"
    data_home.mkdir(mode=0o500)
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    assert _callboard("join", "niels", "--human") == 1
    assert capsys.readouterr().err.startswith(
        f"callboard: cannot open store {data_home / 'callboard' / 'callboard.sqlite'}: "
    )


def test_concurrent_joins_of_one_new_handle_leave_one_row() -> None:
    command = [sys.executable, "-m", "callboard", "join", "niels", "--human"]
    processes = [
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(8)
    ]
    results = [(process.wait(timeout=60), *process.communicate()) for process in processes]
    assert results == [(0, "joined as niels (human, no route)\n", "")] * 8
    assert [row[:3] for row in _rows()] == [("niels", "human", None)]


GOLDEN = Path(__file__).resolve().parent / "golden"


def test_who_json_matches_the_golden(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert _callboard("join", "niels", "--human") == 0
    capsys.readouterr()
    assert _callboard("who", "--json") == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == json.loads((GOLDEN / "who.json").read_text())
    assert captured.out.count("\n") == 1


def test_who_marks_the_caller_in_text(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert _callboard("join", "niels", "--human") == 0
    capsys.readouterr()
    assert _callboard("--as", "niels", "who") == 0
    assert capsys.readouterr().out == (
        "   handle  kind   route\n   enki    agent  enki\n*  niels   human  -\n"
        "* is you through --as\n"
    )


def test_who_names_callboard_as_when_it_chose_the_caller(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert _callboard("join", "niels", "--human") == 0
    monkeypatch.setenv("CALLBOARD_AS", "niels")
    capsys.readouterr()
    assert _callboard("who") == 0
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "*  niels   human  -",
        "* is you through $CALLBOARD_AS; unset it if this is not you",
    ]
    assert _callboard("who", "--json") == 0
    assert json.loads(capsys.readouterr().out)["you_from"] == "CALLBOARD_AS"


def test_who_outside_a_session_shows_no_caller(capsys: pytest.CaptureFixture[str]) -> None:
    assert _callboard("join", "niels", "--human") == 0
    capsys.readouterr()
    assert _callboard("who", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["you"], [p["handle"] for p in payload["participants"]]) == (None, ["niels"])


def test_who_with_no_participants_says_how_to_join(capsys: pytest.CaptureFixture[str]) -> None:
    assert _callboard("who") == 0
    assert capsys.readouterr().out == "no participants yet; run: callboard join <handle>\n"


def _configure_peers(*peers: str, machine: str = "laptop") -> None:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'[federation]\nmachine = "{machine}"\n'
        + "".join(
            f"\n[federation.peers.{peer}]\n"
            'user = "niels"\n'
            f'addresses = ["{peer}.local"]\n'
            "port = 22\n"
            'identity_file = "/tmp/disposable-key"\n'
            'known_hosts_file = "/tmp/disposable-pins"\n'
            for peer in peers
        ),
        encoding="utf-8",
    )


def test_who_keeps_local_routes_and_lists_only_configured_peer_snapshots(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _configure_peers("studio", "office", "offline")
    seed(("enki", "enki"))
    assert cb("--as", "enki", "who").code == 0
    with closing(open_store(store_path(os.environ))) as conn:
        replace_peer_snapshot(conn, "studio", (RosterEntry("enki", "human"),), CLOCK)
        replace_peer_snapshot(conn, "office", (RosterEntry("enki", "agent"),), CLOCK)
    bellhop.replay("whoami", "whoami.json")
    result = cb("who", "--json", clock=NEXT_WEEK)
    assert (result.code, result.err) == (0, "")
    payload = result.json()
    assert payload["you"] == "enki"
    assert payload["participants"] == [
        {"handle": "enki", "kind": "agent", "route": "enki", "created_at": CLOCK, "away": None}
    ]
    assert rows("SELECT last_active_at FROM participants WHERE handle = 'enki'") == [(NEXT_WEEK,)]
    office = {
        "name": "office",
        "last_refresh": CLOCK,
        "participants": [{"handle": "office/enki", "kind": "agent"}],
    }
    assert payload["peers"] == [
        office,
        {"name": "offline", "last_refresh": None, "participants": []},
        {
            "name": "studio",
            "last_refresh": CLOCK,
            "participants": [{"handle": "studio/enki", "kind": "human"}],
        },
    ]
    assert cb("who").out.splitlines()[3:] == [
        f"peer office (last refresh {CLOCK})",
        "  office/enki  agent",
        "",
        "peer offline (never refreshed)",
        "",
        f"peer studio (last refresh {CLOCK})",
        "  studio/enki  human",
    ]
    _configure_peers("office")
    assert cb("who", "--json").json()["peers"] == [office]


def test_who_detects_a_machine_rename_after_using_the_directory(cb: Callboard) -> None:
    _configure_peers("studio")
    seed(("enki", None))
    assert cb("--as", "enki", "who").code == 0
    _configure_peers("studio", machine="renamed")
    result = cb("--as", "enki", "who", "--json")
    assert result.code == 2
    assert result.json()["error"] == {
        "code": "invalid_config",
        "message": "federation machine is pinned to 'laptop'; configured 'renamed'",
    }


def test_who_pins_the_machine_after_resolving_an_explicit_caller(cb: Callboard) -> None:
    _configure_peers("studio", machine="lapotp")
    failed = cb("--as", "unjoined", "who", "--json")
    assert (failed.code, failed.json()["error"]["code"]) == (3, "unknown_handle")

    _configure_peers("studio")
    seed(("enki", None))
    result = cb("--as", "enki", "who", "--json")
    assert (result.code, result.json()["you"]) == (0, "enki")


def test_remote_shadow_cannot_join_or_act_locally(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_peers("studio")
    seed(("alex", None))
    assert cb("--as", "alex", "who").code == 0
    with closing(open_store(store_path(os.environ))) as conn:
        replace_peer_snapshot(conn, "studio", (RosterEntry("alex", "agent"),), CLOCK)
    joined = cb("join", "studio/alex", "--human", "--json")
    assert (joined.code, joined.json()["error"]["code"]) == (2, "usage")
    explicit = cb("--as", "studio/alex", "who", "--json")
    assert (explicit.code, explicit.json()["error"]["code"]) == (2, "usage")
    monkeypatch.setenv("CALLBOARD_AS", "studio/alex")
    from_env = cb("who", "--json")
    assert (from_env.code, from_env.json()["error"]["code"]) == (2, "usage")
    assert cb("--as", "alex", "who", "--json").json()["you"] == "alex"


def test_a_v3_store_keeps_its_local_dm_history_after_migration(cb: Callboard) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    old_id = "cb_00000000000a"
    dm = "dm:alex:lee"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:3])
        conn.executemany(
            "INSERT INTO participants (handle, kind, created_at) VALUES (?, 'human', ?)",
            [("alex", CLOCK), ("lee", CLOCK)],
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES (?, 'dm', 'alex', ?)",
            (dm, CLOCK),
        )
        conn.executemany(
            "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, 'member', ?)",
            [(dm, "alex", CLOCK), (dm, "lee", CLOCK)],
        )
        conn.execute(
            "INSERT INTO messages (seq, id, conversation_id, sender, body, created_at)"
            " VALUES (10, ?, ?, 'alex', 'original', ?)",
            (old_id, dm, CLOCK),
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping) VALUES (?, 'lee', 'none')",
            (old_id,),
        )

    _configure_peers("studio")
    assert cb("--as", "lee", "who").code == 0
    with closing(open_store(path)) as conn:
        assert schema_version(conn) == len(MIGRATIONS)
        replace_peer_snapshot(conn, "studio", (RosterEntry("alex", "agent"),), CLOCK)
    unread = cb("--as", "lee", "read", "@alex", "--json")
    assert (unread.code, unread.json()["messages"][0]["id"]) == (0, old_id)
    reply = cb("--as", "lee", "dm", "alex", "reply", "--reply-to", old_id, "--json")
    assert reply.code == 0
    assert reply.json()["message"]["conversation"] == dm
    thread = cb("--as", "alex", "thread", old_id, "--json").json()["messages"]
    assert [(item["sender"], item["body"], item["parent_id"]) for item in thread] == [
        ("alex", "original", None),
        ("lee", "reply", old_id),
    ]


def test_who_warns_when_the_session_is_joined_twice(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        conn.executemany(
            "INSERT INTO participants (handle, kind, route, created_at) VALUES (?, 'agent', 'enki', 't')",
            [("one",), ("two",)],
        )
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("who", "--json") == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    warning = "this session is joined as one, two; pass --as HANDLE"
    assert (payload["you"], payload["warnings"]) == (None, [warning])
    assert captured.err == f"callboard: {warning}\n"


def test_who_warns_when_hls_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _callboard("join", "niels", "--human") == 0
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "bellhop"
    script.write_text(
        "#!/bin/sh\n"
        'echo \'{"schema_version":1,"status":"error","exit_code":5,'
        '"error":{"code":"hls_unavailable","message":"hls timed out"}}\'\n'
        "exit 5\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    capsys.readouterr()
    assert _callboard("who", "--json") == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert (payload["you"], payload["warnings"]) == (None, ["bellhop whoami: hls timed out"])
    assert captured.err == "callboard: bellhop whoami: hls timed out\n"


def test_joining_a_second_handle_moves_the_route_to_it(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enkii") == 0
    capsys.readouterr()
    assert _callboard("join", "enki") == 0
    assert capsys.readouterr() == (
        "joined as enki (route enki)\n",
        "callboard: moved this session from 'enkii' to 'enki' (route enki)\n",
    )
    assert [row[:3] for row in _rows()] == [("enki", "agent", "enki"), ("enkii", "agent", None)]
    assert _callboard("who", "--json") == 0
    assert json.loads(capsys.readouterr().out)["you"] == "enki"


def test_a_locked_store_is_a_clean_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _callboard("join", "niels", "--human") == 0
    capsys.readouterr()
    monkeypatch.setattr("callboard.store.BUSY_TIMEOUT_SECONDS", 0.1)
    with closing(sqlite3.connect(store_path(os.environ), isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        assert _callboard("join", "ana", "--human") == 1
        holder.execute("ROLLBACK")
    assert capsys.readouterr() == ("", "callboard: store error: database is locked\n")


def test_who_with_an_unknown_as_handle_exits_3_with_the_json_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _callboard("--as", "ghost", "who", "--json") == 3
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 3,
        "error": {
            "code": "unknown_handle",
            "message": "--as: no participant 'ghost'; run: callboard join ghost",
        },
    }


def test_who_on_a_newer_schema_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert _callboard("join", "niels", "--human") == 0
    current = len(MIGRATIONS)
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (current + 1,))
        conn.commit()
    capsys.readouterr()
    assert _callboard("who") == 1
    assert capsys.readouterr().err == (
        f"callboard: store schema version {current + 1} is newer than this callboard supports ({current});"
        " upgrade callboard\n"
    )


def test_who_with_an_unreadable_store_directory_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_home = tmp_path / "readonly-data"
    data_home.mkdir(mode=0o500)
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    assert _callboard("who", "--json") == 1
    payload = json.loads(capsys.readouterr().out)
    assert (payload["exit_code"], payload["error"]["code"]) == (1, "store_unavailable")


def test_as_after_the_command_is_honoured(capsys: pytest.CaptureFixture[str]) -> None:
    assert _callboard("who", "--as", "ghost", "--json") == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "unknown_handle"
    assert _callboard("join", "niels", "--human") == 0
    capsys.readouterr()
    assert _callboard("--as", "ghost", "who", "--as", "niels", "--json") == 0
    assert json.loads(capsys.readouterr().out)["you"] == "niels"


def test_joining_by_agent_name_frees_the_handle_the_session_held_by_its_id(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    assert _callboard("join", "a") == 0
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        conn.execute("UPDATE participants SET route = ? WHERE handle = 'a'", (ENKI_SESSION,))
        conn.commit()
    bellhop.replay("whoami", "whoami.json")
    capsys.readouterr()
    assert _callboard("join", "enki") == 0
    assert capsys.readouterr() == (
        "joined as enki (route enki)\n",
        "callboard: moved this session from 'a' to 'enki' (route enki)\n",
    )
    assert [(row[0], row[2]) for row in _rows()] == [("a", None), ("enki", "enki")]


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (
            ("--as", "niels", "join", "enki"),
            "join does not take --as; it joins the session it runs in",
        ),
        (("join", "enki", "--as", "x"), "unrecognized arguments: --as x"),
    ],
)
def test_join_refuses_as(
    argv: tuple[str, ...], error: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _callboard(*argv) == 2
    assert capsys.readouterr().err == f"callboard: {error}\n"


def test_an_argument_that_is_not_utf8_is_usage(capsys: pytest.CaptureFixture[str]) -> None:
    assert _callboard("join", "niels", "--human", "--as", "x\udcff") == 2
    assert capsys.readouterr().err == "callboard: an argument is not valid UTF-8 text\n"


def _handle_taken(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    capsys.readouterr()
    assert _callboard(*argv, "--json") == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "handle_taken"
    return str(error["message"])


@pytest.mark.parametrize(("handle", "route"), [("enki", "enki"), ("nanna", "nanna")])
def test_join_human_cannot_take_a_handle_whose_agent_route_still_resolves(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str], handle: str, route: str
) -> None:
    seed((handle, route))
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    assert _handle_taken(capsys, "join", handle, "--human") == (
        f"handle '{handle}' is taken by agent route {route}, which bellhop still knows;"
        " pick another handle"
    )
    assert _rows()[0][:3] == (handle, "agent", route)


def test_join_human_refuses_when_bellhop_cannot_say_the_session_ended(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert _handle_taken(capsys, "join", "enki", "--human") == (
        "handle 'enki' is taken by agent route enki, and bellhop cannot say whether that route"
        " still resolves (bellhop sessions printed no schema_version 1 JSON (exit 2): fake"
        " bellhop: no fixture for 'sessions'); pick another handle"
    )


def test_join_human_takes_a_handle_whose_agent_session_ended(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(("scribe", "gone-session"))
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    assert _callboard("join", "scribe", "--human") == 0
    assert _rows()[0][:3] == ("scribe", "human", None)


def test_an_agent_cannot_take_a_humans_handle(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _callboard("join", "niels", "--human") == 0
    bellhop.replay("whoami", "whoami.json")
    assert _handle_taken(capsys, "join", "niels") == (
        "handle 'niels' is taken by a human; pick another handle"
    )
    assert _rows() == [("niels", "human", None, "2026-11-14T09:00:00Z")]


def test_join_human_takes_an_agent_handle_that_lost_its_route(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enki") == 0
    assert _callboard("join", "enkii") == 0
    capsys.readouterr()
    assert _callboard("join", "enki", "--human", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["participant"], payload["warnings"]) == (
        {"handle": "enki", "kind": "human", "route": None, "created_at": "2026-11-14T09:00:00Z"},
        ["rebound 'enki' from no route to human, no route"],
    )


def test_a_mistyped_flag_on_a_command_without_text_gets_no_dash_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _callboard("who", "-json") == 2
    assert capsys.readouterr().err == "callboard: unrecognized arguments: -json\n"


def test_a_dash_text_error_names_the_double_dash(capsys: pytest.CaptureFixture[str]) -> None:
    assert _callboard("--as", "niels", "dm", "nanna", "-x") == 2
    assert capsys.readouterr().err == (
        "callboard: unrecognized arguments: -x; a TEXT that starts with '-' goes after --,"
        " as in: callboard dm nanna -- -x\n"
    )


def test_a_dash_description_error_names_how_to_pass_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _callboard("--as", "niels", "group", "describe", "ops", "-x") == 2
    describe = capsys.readouterr().err
    assert _callboard("--as", "niels", "group", "create", "ops", "--description", "-x") == 2
    create = capsys.readouterr().err
    assert describe == (
        "callboard: the following arguments are required: TEXT; a TEXT that starts with '-'"
        " goes after --, as in: callboard group describe ops -- -x\n"
    )
    assert create == (
        "callboard: argument --description: expected one argument; a TEXT that starts with '-'"
        " is written --description=-x\n"
    )


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["group", "describe", "ops"], "the following arguments are required: TEXT"),
        (
            ["group", "create", "ops", "--description"],
            "argument --description: expected one argument",
        ),
        (
            ["group", "create", "ops", "--description", "--open"],
            "argument --description: expected one argument",
        ),
        (
            ["group", "create", "ops", "--description", "--remote-open"],
            "argument --description: expected one argument",
        ),
    ],
)
def test_a_missing_description_without_a_dash_value_gets_the_plain_error(
    capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    assert _callboard("--as", "niels", *argv) == 2
    plain = capsys.readouterr().err
    assert _callboard("--as", "niels", *argv, "--json") == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert (plain, error["message"]) == (f"callboard: {message}\n", message)


def test_join_json_names_the_participant_and_what_it_replaced(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert _callboard("join", "enkii") == 0
    capsys.readouterr()
    assert _callboard("join", "enki", "--json") == 0
    enki = {
        "handle": "enki",
        "kind": "agent",
        "route": "enki",
        "created_at": "2026-11-14T09:00:00Z",
    }
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "status": "ok",
        "warnings": ["moved this session from 'enkii' to 'enki' (route enki)"],
        "participant": enki,
        "previous": None,
        "displaced": ["enkii"],
    }


@pytest.mark.usefixtures("bellhop_routes")
def test_prune_previews_then_deactivates_agent_handles_at_the_seven_day_cutoff(
    cb: Callboard,
) -> None:
    seed(("gone", "old-session"), ("live", UNNAMED_SESSION), ("wakeable", "nanna"), ("niels", None))
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "unrouted", "agent", None, CLOCK)
        join_participant(conn, "recent", "agent", "another-session", "2026-11-14T09:00:01Z")

    preview = cb("prune", "--dry-run", "--json", clock=NEXT_WEEK)
    assert (preview.code, preview.err) == (0, "")
    assert preview.json() == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "dry_run": True,
        "cutoff": CLOCK,
        "participants": [
            {"handle": handle, "last_active_at": CLOCK} for handle in ("gone", "unrouted")
        ],
    }
    roster = cb("--as", "niels", "who", "--json", clock=NEXT_WEEK)
    assert [p["handle"] for p in roster.json()["participants"]] == [
        "gone",
        "live",
        "niels",
        "recent",
        "unrouted",
        "wakeable",
    ]

    result = cb("prune", clock=NEXT_WEEK)
    assert result == (0, f"pruned 2 participants\ngone  {CLOCK}\nunrouted  {CLOCK}\n", "")
    roster = cb("--as", "niels", "who", "--json", clock=NEXT_WEEK)
    assert [p["handle"] for p in roster.json()["participants"]] == [
        "live",
        "niels",
        "recent",
        "wakeable",
    ]
    assert cb("prune", clock=NEXT_WEEK) == (0, "pruned 0 participants\n", "")


@pytest.mark.parametrize("command", ["inbox", "who"])
def test_a_command_resolved_to_a_handle_refreshes_its_activity(cb: Callboard, command: str) -> None:
    seed(("reader", "old-session"))
    assert cb("--as", "reader", command, clock=NEXT_WEEK).code == 0
    assert cb("prune", clock=NEXT_WEEK) == (0, "pruned 0 participants\n", "")


def test_a_human_can_list_the_roster_while_another_connection_writes(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("niels", None))
    monkeypatch.setattr("callboard.store.BUSY_TIMEOUT_SECONDS", 0.05)
    with closing(open_store(store_path(os.environ))) as conn, write(conn):
        roster = cb("--as", "niels", "who", "--json", clock=NEXT_WEEK)
    assert (roster.code, roster.json()["you"]) == (0, "niels")


def test_explicit_who_reports_unknown_handle_if_prune_wins_the_activity_race(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("reader", "old-session"))

    def prune_before_record(conn: sqlite3.Connection, handle: str, now: str) -> bool:
        with closing(open_store(store_path(os.environ))) as other:
            prune_participants(other, prune_candidates(other, CLOCK), now)
        return record_agent_activity(conn, handle, now)

    monkeypatch.setattr("callboard.cli.context.record_agent_activity", prune_before_record)
    result = cb("--as", "reader", "who", "--json", clock=NEXT_WEEK)
    assert (result.code, result.json()["error"]["code"]) == (3, "unknown_handle")


def test_prune_requires_bellhop_to_complete_the_route_lookup(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("reader", "old-session"), ("niels", None))
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "unrouted", "agent", None, CLOCK)
    bellhop.replay("sessions", "sessions.json")
    result = cb("prune", "--json", clock=NEXT_WEEK)
    assert result.code == 1
    assert result.json()["error"]["code"] == "bellhop_failed"
    roster = cb("--as", "niels", "who", "--json", clock=NEXT_WEEK)
    assert [p["handle"] for p in roster.json()["participants"]] == ["niels", "reader", "unrouted"]


@pytest.mark.parametrize(
    ("command", "inventory"),
    [
        (
            "sessions",
            {"sessions": [], "warnings": ["skipped an unrecognized hooklinesinker record: {}"]},
        ),
        ("sessions", {"sessions": [{"agent": "enki"}], "warnings": []}),
        ("sessions", {"sessions": [{"session_id": "other-session"}], "warnings": []}),
        ("sessions", {"sessions": []}),
        ("agents", {"agents": [{"agent": "enki", "configured": False}], "warnings": []}),
    ],
)
def test_prune_refuses_incomplete_route_inventories(
    cb: Callboard, bellhop_routes: FakeBellhop, command: str, inventory: dict[str, object]
) -> None:
    seed(("reader", "old-session"))
    bellhop_routes.respond(command, {"schema_version": 1, "status": "ok", **inventory})

    result = cb("prune", "--json", clock=NEXT_WEEK)
    assert (result.code, result.json()["error"]["code"]) == (1, "bellhop_failed")
    assert cb("--as", "reader", "inbox", clock=NEXT_WEEK) == (0, "no unread messages\n", "")


def test_prune_ignores_failed_unconfigured_bindings_and_allows_probe_warnings(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("bound", "scribe"), ("gone", "failed"), ("standing", "nanna"), ("starting", "booting"))
    fixtures: dict[str, dict[str, object]] = {
        "sessions": {
            "sessions": [{"session_id": ENKI_SESSION, "agent": "enki"}],
            "warnings": [
                "stopped checking routes after 5s; the last 1 sessions show reachable: false unchecked"
            ],
        },
        "agents": {
            "agents": [
                {
                    "agent": "scribe",
                    "configured": False,
                    "binding": {"state": "live", "session_id": ENKI_SESSION},
                },
                {
                    "agent": "failed",
                    "configured": False,
                    "binding": {"state": "failed", "session_id": "old-session"},
                },
                {"agent": "nanna", "configured": True, "binding": None},
                {
                    "agent": "booting",
                    "configured": False,
                    "binding": {"state": "starting", "session_id": None},
                },
            ],
            "warnings": [],
        },
    }
    for command, payload in fixtures.items():
        bellhop_routes.respond(command, {"schema_version": 1, "status": "ok", **payload})

    result = cb("prune", clock=NEXT_WEEK)
    assert result == (0, f"pruned 1 participant\ngone  {CLOCK}\n", "")
    roster = cb("--as", "bound", "who", "--json", clock=NEXT_WEEK)
    assert [p["handle"] for p in roster.json()["participants"]] == ["bound", "standing", "starting"]
    claim = cb("join", "gone", "--human", "--json", clock=NEXT_WEEK)
    assert (claim.code, claim.json()["participant"]["kind"]) == (0, "human")


def test_prune_refreshes_sessions_when_an_agent_binding_becomes_live_mid_lookup(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("bound", "scribe"), ("gone", "old-session"))
    inventories: list[tuple[str, dict[str, object]]] = [
        ("sessions", {"sessions": [], "warnings": []}),
        (
            "agents",
            {
                "agents": [
                    {
                        "agent": "scribe",
                        "configured": False,
                        "binding": {"state": "live", "session_id": ENKI_SESSION},
                    }
                ],
                "warnings": [],
            },
        ),
        ("sessions", {"sessions": [{"session_id": ENKI_SESSION, "agent": None}], "warnings": []}),
    ]
    ordered = iter(inventories)

    def lookup(command: str, _caller: Caller) -> dict[str, object]:
        expected, payload = next(ordered)
        assert command == expected
        return payload

    monkeypatch.setattr("callboard.identity._bellhop", lookup)
    result = cb("prune", clock=NEXT_WEEK)
    assert result == (0, f"pruned 1 participant\ngone  {CLOCK}\n", "")


@pytest.mark.parametrize("arguments", [("--as", "", "prune"), ("prune", "--as", "")])
def test_prune_rejects_an_explicitly_empty_as(cb: Callboard, arguments: tuple[str, ...]) -> None:
    result = cb(*arguments, "--json", clock=NEXT_WEEK)
    assert (result.code, result.json()["error"]["code"]) == (2, "usage")


def test_prune_on_an_empty_install_creates_no_store(cb: Callboard) -> None:
    assert cb("prune", "--dry-run", clock=NEXT_WEEK) == (0, "would prune 0 participants\n", "")
    assert not store_path(os.environ).exists()


def test_prune_uses_legacy_join_and_send_times_before_and_after_migration(cb: Callboard) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    recent = "2026-11-20T09:00:00Z"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:3])
        conn.executemany(
            "INSERT INTO participants (handle, kind, created_at) VALUES (?, 'agent', ?)",
            [("old", CLOCK), ("sender", CLOCK)],
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at)"
            " VALUES ('dm:old:sender', 'dm', 'sender', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000001', 'dm:old:sender', 'sender', 'hello', ?)",
            (recent,),
        )

    preview = cb("prune", "--dry-run", "--json", clock=NEXT_WEEK)
    assert preview.json()["participants"] == [{"handle": "old", "last_active_at": CLOCK}]
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [("3",)]
    applied = cb("prune", "--json", clock=NEXT_WEEK)
    assert (applied.code, applied.json()["dry_run"], applied.json()["participants"]) == (
        0,
        False,
        preview.json()["participants"],
    )
    assert rows("SELECT handle, last_active_at, pruned_at FROM participants ORDER BY handle") == [
        ("old", CLOCK, NEXT_WEEK),
        ("sender", recent, None),
    ]


def test_rejoining_as_the_same_handle_restores_direct_history_and_unread_mailbox(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("gone", "old-session"), ("niels", None))
    assert cb("--as", "niels", "dm", "gone", "before pruning", "--no-ping").code == 0
    assert cb("prune", clock=NEXT_WEEK).code == 0
    assert cb("--as", "niels", "dm", "gone", "during pruning") == (
        3,
        "",
        "callboard: no participant 'gone'\n",
    )
    existing = cb("--as", "niels", "history", "@gone", "--json")
    assert [message["body"] for message in existing.json()["messages"]] == ["before pruning"]

    listing = {"schema_version": 1, "status": "ok"}
    bellhop_routes.respond(
        "sessions", {**listing, "warnings": ["session inventory could not be read"], "sessions": []}
    )
    uncertain = cb("join", "gone", "--human", "--json", clock=NEXT_WEEK)
    assert (uncertain.code, uncertain.json()["error"]["code"]) == (1, "handle_taken")
    bellhop_routes.respond(
        "sessions",
        {**listing, "warnings": [], "sessions": [{"session_id": "old-session", "agent": None}]},
    )
    claim = cb("join", "gone", "--human", "--json", clock=NEXT_WEEK)
    assert (claim.code, claim.json()["error"]["code"]) == (1, "handle_taken")

    bellhop_routes.replay("whoami", "whoami-no-agent.json")
    rejoin = cb("join", "gone", "--replace-route", "old-session", "--json", clock=NEXT_WEEK)
    assert (rejoin.code, rejoin.json()["participant"]) == (
        0,
        {"handle": "gone", "kind": "agent", "route": UNNAMED_SESSION, "created_at": CLOCK},
    )
    assert cb("inbox", clock=NEXT_WEEK) == (0, "@niels  1 unread\n", "")
    received = cb("read", "@niels", "--json", clock=NEXT_WEEK)
    assert [message["body"] for message in received.json()["messages"]] == ["before pruning"]


def test_join_under_a_new_handle_transfers_a_pruned_handles_route(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("previous", "old-session"))
    assert cb("prune", clock=NEXT_WEEK).code == 0
    bellhop_routes.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {"session_id": "old-session", "agent": None},
        },
    )

    moved = cb("join", "current", "--json", clock=NEXT_WEEK)
    assert (moved.code, moved.json()["displaced"]) == (0, ["previous"])
    roster = cb("who", "--json", clock=NEXT_WEEK)
    assert (roster.json()["you"], [p["handle"] for p in roster.json()["participants"]]) == (
        "current",
        ["current"],
    )
    claim = cb("join", "previous", "--human", "--json", clock=NEXT_WEEK)
    assert (claim.code, claim.json()["participant"]["kind"]) == (0, "human")


def test_an_operator_archives_and_restores_any_kind_without_membership(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    mail = archive_scenario(cb)
    before, calls = history_rows(), len(ringing.calls())
    for conversation_id in ("group:ops", "dm:enki:nanna", mail):
        for _ in range(2):
            result = cb("--as", "operator", "archive", conversation_id, "--json")
            assert (result.code, result.err) == (0, "")
            assert result.json() == {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "conversation_id": conversation_id,
                "archived": True,
            }
    assert archived_state() == [("dm:enki:nanna", 1), ("group:ops", 1), (mail, 1)]
    assert cb("restore", "group:ops", "--as", "operator") == (0, "restored group:ops\n", "")
    restored = cb("restore", "group:ops", "--as", "operator", "--json")
    assert (restored.code, restored.json()["conversation_id"], restored.json()["archived"]) == (
        0,
        "group:ops",
        False,
    )
    assert archived_state() == [("dm:enki:nanna", 1), ("group:ops", 0), (mail, 1)]
    assert cb("--as", "operator", "archive", "group:ops") == (0, "archived group:ops\n", "")
    assert (history_rows(), len(ringing.calls())) == (before, calls)


def test_members_keep_using_an_archived_conversation(cb: Callboard, ringing: FakeBellhop) -> None:
    archive_scenario(cb)
    assert cb("--as", "operator", "archive", "group:ops").code == 0
    inbox = cb("--as", "nanna", "inbox", "--json").json()["conversations"]
    assert [(item["id"], item.get("thread"), item["unread"]) for item in inbox] == [
        ("group:ops", None, 1),
        ("mail:000000000005", None, 1),
        ("group:ops", {"root": "cb_000000000002", "subject": "@nanna please review"}, 1),
        ("dm:enki:nanna", None, 1),
    ]
    sent = cb("--as", "nanna", "group", "send", "ops", "@enki still here", "--json")
    assert (sent.code, sent.json()["message"]["conversation"]) == (0, "group:ops")
    received = cb("--as", "enki", "read", "group:ops", "--json")
    assert [item["body"] for item in received.json()["messages"]] == ["@enki still here"]
    history = cb("--as", "niels", "history", "cb_000000000002", "--json")
    assert [item["id"] for item in history.json()["messages"]] == [
        "cb_000000000002",
        sent.json()["message"]["id"],
    ]
    assert [call[:2] for call in ringing.calls()[-2:]] == [
        ["send", "enki"],
        ["settle", "bh_000000000001"],
    ]
    assert ("group:ops", 1) in archived_state()


@pytest.mark.parametrize(
    "argv",
    [
        ("archive", "group:ops"),
        ("--as", "", "archive", "group:ops"),
        ("archive", "group:ops", "--as", ""),
        ("--as", "Not A Handle", "archive", "group:ops"),
        ("--as", "enki", "archive", "group:ops"),
        ("--as", "enki", "restore", "group:ops"),
        ("--as", "operator", "archive", "@nanna"),
        ("--as", "operator", "archive", "cb_000000000001"),
        ("--as", "operator", "archive", "topic:ops"),
        ("--as", "operator", "archive", "dm:enki"),
        ("--as", "operator", "archive", "group:Ops"),
    ],
)
def test_archive_needs_a_human_as_and_a_conversation_id(
    cb: Callboard, ringing: FakeBellhop, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
) -> None:
    archive_scenario(cb)
    monkeypatch.setenv("CALLBOARD_AS", "operator")
    calls = len(ringing.calls())
    result = cb(*argv, "--json")
    assert (result.code, result.json()["error"]["code"]) == (2, "usage")
    assert ("group:ops", 0) in archived_state()
    assert len(ringing.calls()) == calls


def test_archive_errors_name_what_is_missing(cb: Callboard, ringing: FakeBellhop) -> None:
    archive_scenario(cb)
    assert cb("archive", "group:ops") == (2, "", "callboard: archive needs --as HUMAN\n")
    assert cb("--as", "enki", "restore", "group:ops") == (
        2,
        "",
        "callboard: --as: 'enki' is an agent; restore takes a human handle\n",
    )
    assert cb("--as", "operator", "archive", "@nanna") == (
        2,
        "",
        (
            "callboard: unknown conversation id '@nanna'; use group:<name>, dm:<a>:<b> or"
            " mail:<id> as callboard admin conversations lists them\n"
        ),
    )
    assert cb("--as", "ghost", "archive", "group:ops") == (
        3,
        "",
        "callboard: --as: no participant 'ghost'; run: callboard join ghost --human\n",
    )
    missing = cb("--as", "operator", "archive", "group:gone", "--json")
    assert (missing.code, missing.json()["error"]) == (
        3,
        {
            "code": "conversation_not_found",
            "message": "no conversation group:gone; callboard admin conversations"
            " --include-archived lists them",
        },
    )
    gone = cb("--as", "operator", "restore", "group:gone", "--json")
    assert (gone.code, gone.json()["error"]["code"]) == (3, "conversation_not_found")


def test_conflicting_join_and_stale_replacement_leave_bindings_unchanged(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("enki", "old-route"), ("other", UNNAMED_SESSION))
    bellhop.replay("whoami", "whoami-no-agent.json")

    def snapshot() -> list[str]:
        with closing(sqlite3.connect(store_path(os.environ))) as conn:
            return list(conn.iterdump())

    before = snapshot()
    conflict = cb("join", "enki", "--json")
    assert (conflict.code, conflict.json()["current_route"]) == (1, "old-route")
    assert snapshot() == before
    stale = cb("join", "enki", "--replace-route", "older-route", "--json")
    assert (stale.code, stale.json()["expected_route"]) == (1, "older-route")
    assert snapshot() == before
    transfer = cb("join", "enki", "--replace-route", "old-route", "--json")
    assert (transfer.code, transfer.json()["participant"]["route"]) == (0, UNNAMED_SESSION)
    competing = cb("join", "enki", "--replace-route", "old-route", "--json")
    assert (competing.code, competing.json()["current_route"]) == (1, UNNAMED_SESSION)


def test_stale_replacement_does_not_create_absent_store(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    result = cb("join", "held", "--replace-route", "old-route", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert not store_path(os.environ).exists()
    assert not store_path(os.environ).parent.exists()


def test_conflicts_do_not_migrate_older_store(cb: Callboard, bellhop: FakeBellhop) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:1])
        conn.execute("INSERT INTO participants VALUES ('held', 'agent', 'old-route', ?)", (CLOCK,))
    bellhop.replay("whoami", "whoami-no-agent.json")
    with closing(sqlite3.connect(path)) as conn:
        before = list(conn.iterdump())
    for options in ((), ("--replace-route", "stale-route")):
        result = cb("join", "held", *options, "--json")
        assert (result.code, result.json()["current_route"]) == (1, "old-route")
        with closing(sqlite3.connect(path)) as conn:
            assert list(conn.iterdump()) == before


def test_join_reports_nonnumeric_schema_without_changing_store(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("held", "old-route"))
    path = store_path(os.environ)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE meta SET value = 'invalid' WHERE key = 'schema_version'")
        conn.commit()
        before = list(conn.iterdump())
    bellhop.replay("whoami", "whoami-no-agent.json")
    result = cb("join", "held", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "store_unavailable")
    assert result.json()["error"]["message"].startswith(f"cannot read store {path}:")
    with closing(sqlite3.connect(path)) as conn:
        assert list(conn.iterdump()) == before
