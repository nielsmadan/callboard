import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from callboard.bellhop_client import caller_for
from callboard.cli.dispatch import run
from callboard.cli.doctor import Check, StoreSnapshot, check_bellhop, check_data_dir, check_store
from callboard.conversations import ensure_dm
from callboard.paths import config_path, data_dir, store_path
from callboard.store import MIGRATIONS, connect, join_participant, migrate, open_store
from helpers import CLOCK, FAKES, NEXT_WEEK, Callboard, FakeBellhop, rows, runtime, seed


def _doctor(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    code = run(["doctor", "--json"], runtime())
    return code, json.loads(capsys.readouterr().out)


def _statuses(payload: dict[str, object]) -> dict[str, str]:
    checks = payload["checks"]
    assert isinstance(checks, list)
    return {check["name"]: check["status"] for check in checks}


def _seed(*members: tuple[str, str | None]) -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        for handle, route in members:
            join_participant(conn, handle, "agent" if route else "human", route, "t")


def test_a_fresh_install_warns_about_the_missing_store_and_passes(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = _doctor(capsys)
    assert code == 0
    assert payload["status"] == "ok"
    assert _statuses(payload) == {
        "data_dir": "warn",
        "store": "warn",
        "bellhop": "ok",
        "routes": "ok",
        "config": "ok",
    }
    assert payload["unresolved"] == []
    assert not data_dir(os.environ).exists()


def test_routes_that_no_longer_resolve_are_listed(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    _seed(
        ("enki", "enki"),
        ("reviewer", "2e20ffff-0000-4000-8000-000000000002"),
        ("gone", "0b0b0b0b-dead-4c8e-9d3b-1f6a2e8c0d47"),
        ("sleeper", "nanna"),
        ("bound", "scribe"),
        ("stranger", "nergal"),
        ("niels", None),
    )
    code, payload = _doctor(capsys)
    assert code == 0
    assert _statuses(payload) == {
        "data_dir": "ok",
        "store": "ok",
        "bellhop": "ok",
        "routes": "warn",
        "config": "ok",
    }
    assert payload["unresolved"] == [
        {"handle": "gone", "route": "0b0b0b0b-dead-4c8e-9d3b-1f6a2e8c0d47"},
        {"handle": "stranger", "route": "nergal"},
    ]
    assert bellhop.calls() == [
        ["sessions", "--json", "--read-only", "--no-probe"],
        ["agents", "--json", "--read-only"],
    ]


def test_all_routes_resolving_passes_in_text(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("agents", "agents.json")
    _seed(("enki", "enki"))
    assert run(["doctor"], runtime()) == 0
    assert capsys.readouterr() == (
        (
            f"ok    data_dir  {data_dir(os.environ)}\n"
            f"ok    store     schema version {len(MIGRATIONS)}, 1 participants\n"
            f"ok    bellhop   {FAKES / 'bellhop'}\n"
            "ok    routes    1 routes listed or configured\n"
            f"ok    config    {config_path(os.environ)} absent; using the defaults\n"
            "route: enki (enki): configured\n"
        ),
        "",
    )


def test_a_failing_bellhop_sessions_call_is_a_warning(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(("enki", "enki"))
    code, payload = _doctor(capsys)
    assert code == 0
    checks = payload["checks"]
    assert isinstance(checks, list)
    assert checks[3] == {
        "name": "routes",
        "status": "warn",
        "detail": (
            "cannot check routes; bellhop sessions printed no schema_version 1 JSON (exit 2):"
            " fake bellhop: no fixture for 'sessions'; bellhop agents printed no schema_version 1 JSON"
            " (exit 2): fake bellhop: no fixture for 'agents'"
        ),
    }


def test_reping_rings_pending_receipts_for_active_handles(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("niels", None), ("gone", "old-session"), ("enki", "enki"))
    assert cb("--as", "niels", "dm", "gone", "retry this").code == 0
    assert cb("--as", "niels", "dm", "enki", "retry this too").code == 0
    assert cb("prune", clock=NEXT_WEEK) == (0, "pruned 0 participants\n", "")
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE participants SET pruned_at = ? WHERE handle = 'gone'", (NEXT_WEEK,))
        conn.commit()

    bellhop_routes.replay("send", "send-pending.json")
    reping = cb("doctor", "--reping", "--json", clock=NEXT_WEEK)
    assert (reping.code, reping.json()["repinged"]) == (0, 1)
    assert [call[1] for call in bellhop_routes.calls() if call[0] == "send"] == [
        "old-session",
        "enki",
        "enki",
    ]


def test_missing_bellhop_fails_with_the_error_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(("enki", "enki"))
    code, payload = _doctor(capsys)
    assert code == 1
    assert {key: payload[key] for key in ("schema_version", "status", "exit_code", "error")} == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 1,
        "error": {"code": "doctor_failed", "message": "1 check failed: bellhop"},
    }
    assert _statuses(payload) == {
        "data_dir": "ok",
        "store": "ok",
        "bellhop": "fail",
        "routes": "warn",
        "config": "ok",
    }


def test_failures_are_named_on_stderr_in_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "file-home"))
    (tmp_path / "file-home").mkdir()
    (tmp_path / "file-home" / "callboard").write_text("")
    assert run(["doctor"], runtime()) == 1
    captured = capsys.readouterr()
    assert captured.err == "callboard: 2 checks failed: data_dir, bellhop\n"
    assert captured.out.splitlines()[0] == (
        f"fail  data_dir  {tmp_path / 'file-home' / 'callboard'} is not a directory"
    )


def test_data_dir_checks(tmp_path: Path) -> None:
    uid = os.getuid()
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    assert check_data_dir(tmp_path, uid) == Check("data_dir", "ok", str(tmp_path))
    assert check_data_dir(tmp_path, uid + 1) == Check(
        "data_dir", "fail", f"{tmp_path} is owned by uid {uid}, not {uid + 1}"
    )
    assert check_data_dir(locked, uid) == Check("data_dir", "fail", f"{locked} is not writable")


def test_store_checks(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    current = len(MIGRATIONS)
    open_store(path).close()
    assert check_store(path) == StoreSnapshot(
        Check("store", "ok", f"schema version {current}, 0 participants"),
        [],
        [],
        frozenset(),
    )
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (current + 1,))
        conn.commit()
    assert check_store(path) == StoreSnapshot(
        Check(
            "store",
            "fail",
            f"schema version {current + 1} is newer than this callboard ({current})",
        ),
        [],
        [],
        frozenset(),
    )
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    assert check_store(empty) == StoreSnapshot(
        Check("store", "warn", f"schema version 0; migrates to {current} on next use"),
        [],
        [],
        frozenset(),
    )
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"definitely not sqlite" * 50)
    snapshot = check_store(corrupt)
    assert (snapshot.check.status, snapshot.members) == ("fail", [])
    assert snapshot.check.detail.startswith(f"cannot read {corrupt}: ")


@pytest.mark.parametrize("version", [len(MIGRATIONS) - 2, len(MIGRATIONS) - 1])
def test_reping_upgrades_a_legacy_store_and_rings_existing_receipts(
    cb: Callboard,
    ringing: FakeBellhop,
    version: int,
) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:version])
        join_participant(conn, "enki", "human", None, CLOCK)
        join_participant(conn, "nanna", "agent", "sess-nanna", CLOCK)
        conversation = ensure_dm(conn, "enki", "nanna", CLOCK)
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_ffffffffffff', ?, 'enki', 'legacy body', ?)",
            (conversation, CLOCK),
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
            " VALUES ('cb_ffffffffffff', 'nanna', 'idle', 'pending', 1)"
        )

    assert cb("doctor", "--json").json()["checks"][1]["status"] == "warn"
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [(str(version),)]
    result = cb("doctor", "--reping", "--json")
    assert (result.code, result.json()["checks"][1]["status"], result.json()["repinged"]) == (
        0,
        "ok",
        1,
    )
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [(str(len(MIGRATIONS)),)]
    [ping] = [entry for entry in ringing.entries() if entry["argv"][0] == "send"]
    assert ping["stdin"] == "callboard cb_ffffffffffff dm from enki: legacy body"


def test_an_inaccessible_data_dir_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(("niels", None))
    directory = data_dir(os.environ)
    directory.chmod(0o000)
    try:
        code, payload = _doctor(capsys)
    finally:
        directory.chmod(0o700)
    assert code == 1
    checks = payload["checks"]
    assert isinstance(checks, list)
    assert checks[:2] == [
        {"name": "data_dir", "status": "fail", "detail": f"{directory} is not writable"},
        {
            "name": "store",
            "status": "fail",
            "detail": f"cannot access {directory / 'callboard.sqlite'}: Permission denied",
        },
    ]


def test_an_unstatable_data_dir_fails_cleanly(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(0o000)
    try:
        assert check_data_dir(parent / "callboard", os.getuid()) == Check(
            "data_dir", "fail", f"cannot access {parent / 'callboard'}: Permission denied"
        )
    finally:
        parent.chmod(0o700)


def test_a_broken_config_is_a_failed_check_and_the_rest_still_runs(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True)
    path.write_text('ping_command = "bellhop"\n')
    code, payload = _doctor(capsys)
    assert code == 1
    assert payload["error"] == {"code": "doctor_failed", "message": "1 check failed: config"}
    assert _statuses(payload) == {
        "data_dir": "warn",
        "store": "warn",
        "bellhop": "ok",
        "routes": "ok",
        "config": "fail",
    }
    checks = payload["checks"]
    assert isinstance(checks, list)
    assert checks[4]["detail"] == (
        f"{path}: ping_command must be a non-empty list of strings; got 'bellhop';"
        " using the defaults"
    )


def test_doctor_classifies_inventory_and_does_not_change_store(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("sleeping", "nanna"), ("bound", "scribe"), ("missing", "missing"), ("person", None))
    before = rows("SELECT * FROM participants ORDER BY handle")
    result = cb("doctor", "--json")
    assert {row["handle"]: row["status"] for row in result.json()["routes"]} == {
        "bound": "listed",
        "missing": "not_listed",
        "sleeping": "configured",
    }
    assert rows("SELECT * FROM participants ORDER BY handle") == before
    bellhop_routes.respond(
        "sessions",
        {"schema_version": 1, "status": "ok", "warnings": ["incomplete"], "sessions": []},
    )
    result = cb("doctor", "--json")
    assert {row["handle"]: row["status"] for row in result.json()["routes"]} == {
        "bound": "unknown",
        "missing": "unknown",
        "sleeping": "configured",
    }


def test_failed_ring_is_stored_and_diagnosed_without_replay(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("sender", None), ("recipient", "old-session"))
    bellhop_routes.replay("send", "send-target-not-found.json")
    sent = cb("--as", "sender", "dm", "recipient", "private content", "--json")
    assert sent.code == 0
    message_id = sent.json()["message"]["id"]
    assert rows("SELECT body FROM messages WHERE id = ?", message_id) == [("private content",)]
    before = rows("SELECT * FROM receipts")
    calls = len([call for call in bellhop_routes.calls() if call[0] == "send"])
    result = cb("doctor", "--json")
    assert result.json()["failed_receipts"] == [
        {
            "message_id": message_id,
            "recipient": "recipient",
            "ping_state": "failed",
            "bellhop_id": None,
        }
    ]
    assert "private content" not in result.out
    assert rows("SELECT * FROM receipts") == before
    assert len([call for call in bellhop_routes.calls() if call[0] == "send"]) == calls


def test_old_bellhop_is_unknown_without_mutating_fallback(
    cb: Callboard, bellhop_routes: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("recipient", "old-session"))
    monkeypatch.setenv("FAKE_BELLHOP_OLD_INVENTORY", "1")
    result = cb("doctor", "--json")
    assert result.code == 0
    assert result.json()["routes"][0]["status"] == "unknown"
    assert "unrecognized arguments" in result.json()["checks"][3]["detail"]
    assert bellhop_routes.calls() == [
        ["sessions", "--json", "--read-only", "--no-probe"],
        ["agents", "--json", "--read-only"],
    ]


def test_partial_inventory_keeps_positive_evidence(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("sleeping", "nanna"), ("other", "missing"))
    payload = json.loads((Path(__file__).parent / "contract" / "agents.json").read_text())
    payload["warnings"] = ["incomplete discovery"]
    bellhop_routes.respond("agents", payload)
    result = cb("doctor", "--json")
    assert {row["handle"]: row["status"] for row in result.json()["routes"]} == {
        "other": "unknown",
        "sleeping": "configured",
    }


def test_doctor_reports_receipt_table_failure_as_store_check(cb: Callboard) -> None:
    seed(("person", None))
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        conn.execute("DROP TABLE receipts")
        conn.commit()
    result = cb("doctor", "--json")
    assert result.json()["error"]["code"] == "doctor_failed"
    assert result.json()["checks"][1]["status"] == "fail"


def test_inventory_nonzero_ok_response_is_unknown(
    cb: Callboard, bellhop_routes: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("session", "2e2042a9-937c-4e03-ba25-74b5ba14a58f"), ("sleeper", "nanna"))
    monkeypatch.setenv("FAKE_BELLHOP_SESSIONS_EXIT", "1")
    result = cb("doctor", "--json")
    assert {row["handle"]: row["status"] for row in result.json()["routes"]} == {
        "session": "unknown",
        "sleeper": "configured",
    }
    assert "exited 1 despite an ok response" in result.json()["checks"][3]["detail"]


def test_agent_inventory_nonzero_ok_does_not_hide_listed_sessions(
    cb: Callboard, bellhop_routes: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("session", "2e2042a9-937c-4e03-ba25-74b5ba14a58f"), ("sleeper", "nanna"))
    monkeypatch.setenv("FAKE_BELLHOP_AGENTS_EXIT", "1")
    result = cb("doctor", "--json")
    assert {row["handle"]: row["status"] for row in result.json()["routes"]} == {
        "session": "listed",
        "sleeper": "unknown",
    }
    assert "exited 1 despite an ok response" in result.json()["checks"][3]["detail"]


def test_impossible_agent_inventory_keeps_positives_but_not_absence(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("sessions", "sessions.json")
    fixture = json.loads((Path(__file__).parent / "contract" / "agents.json").read_text())
    fixture["agents"].append({"agent": "invalid", "configured": False, "binding": None})
    bellhop.respond("agents", fixture)
    _seed(("named", "nanna"), ("gone", "missing-route"))
    code, payload = _doctor(capsys)
    assert code == 0
    assert payload["routes"] == [
        {"handle": "gone", "route": "missing-route", "status": "unknown"},
        {"handle": "named", "route": "nanna", "status": "configured"},
    ]
    assert payload["unresolved"] == []
    assert _statuses(payload)["routes"] == "warn"


def test_duplicate_agent_inventory_keeps_each_positive_binding(
    bellhop: FakeBellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    bellhop.replay("sessions", "sessions.json")
    fixture = json.loads((Path(__file__).parent / "contract" / "agents.json").read_text())
    fixture["agents"].append(
        {
            "agent": "scribe",
            "configured": False,
            "binding": {"state": "live", "session_id": "missing"},
        }
    )
    fixture["agents"].append(
        {
            "agent": "failed",
            "configured": False,
            "binding": {"state": "failed"},
        }
    )
    bellhop.respond("agents", fixture)
    _seed(("bound", "scribe"), ("gone", "missing-route"))
    code, payload = _doctor(capsys)
    assert code == 0
    assert payload["routes"] == [
        {"handle": "bound", "route": "scribe", "status": "listed"},
        {"handle": "gone", "route": "missing-route", "status": "unknown"},
    ]
    assert payload["unresolved"] == []
    assert _statuses(payload)["routes"] == "warn"


OPENCODE_ROUTE = "ses_doctor1"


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
    joined = cb("join", handle, "--native-session", OPENCODE_ROUTE, "--json")
    assert joined.code == 0, joined.err


def _inventories(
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


def _opencode_session(session_id: str = OPENCODE_ROUTE, **changes: object) -> dict[str, object]:
    return {
        "session_id": session_id,
        "harness": "opencode",
        "agent": None,
    } | changes


def _opencode_agent(
    name: str = OPENCODE_ROUTE,
    *,
    configured: bool = True,
    state: str | None = None,
    session_id: str | None = None,
) -> dict[str, object]:
    binding = None if state is None else {"state": state, "session_id": session_id}
    return {"agent": name, "configured": configured, "binding": binding}


def test_reping_reports_newly_failed_receipts_and_keeps_historical_scope(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("sender", None), ("earlier", "older-session"), ("recipient", "old-session"))
    bellhop_routes.replay("send", "send-target-not-found.json")
    historical = cb("--as", "sender", "dm", "earlier", "already read failure", "--json")
    assert historical.code == 0
    historical_id = historical.json()["message"]["id"]
    assert cb("--as", "earlier", "read", historical_id).code == 0

    bellhop_routes.replay("send", "send-hls-unavailable.json")
    pending = cb("--as", "sender", "dm", "recipient", "will fail on reping", "--json")
    assert pending.code == 0
    pending_id = pending.json()["message"]["id"]

    before = cb("doctor", "--json")
    assert before.json()["failed_receipts"] == [
        {
            "message_id": historical_id,
            "recipient": "earlier",
            "ping_state": "failed",
            "bellhop_id": None,
        }
    ]

    bellhop_routes.replay("send", "send-target-not-found.json")
    reping_json = cb("doctor", "--reping", "--json")
    assert (reping_json.code, reping_json.json()["repinged"]) == (0, 1)
    assert "already read failure" not in reping_json.out
    assert "will fail on reping" not in reping_json.out
    assert "will fail on reping" not in reping_json.err
    assert reping_json.json()["failed_receipts"] == [
        {
            "message_id": historical_id,
            "recipient": "earlier",
            "ping_state": "failed",
            "bellhop_id": None,
        },
        {
            "message_id": pending_id,
            "recipient": "recipient",
            "ping_state": "failed",
            "bellhop_id": None,
        },
    ]

    bellhop_routes.replay("send", "send-hls-unavailable.json")
    second = cb("--as", "sender", "dm", "recipient", "second failure", "--json")
    assert second.code == 0
    second_id = second.json()["message"]["id"]

    bellhop_routes.replay("send", "send-target-not-found.json")
    reping_text = cb("doctor", "--reping")
    assert reping_text.code == 0
    assert "second failure" not in reping_text.out
    assert "second failure" not in reping_text.err
    output_lines = reping_text.out.splitlines()
    re_rang_index = output_lines.index("re-rang 1 receipts")
    assert output_lines[re_rang_index - 3 : re_rang_index] == [
        f"failed receipt: {historical_id} to earlier",
        f"failed receipt: {pending_id} to recipient",
        f"failed receipt: {second_id} to recipient",
    ]


def test_failed_invitation_on_reping_keeps_existing_failed_receipts_scope(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("sender", None))
    bellhop_routes.replay("send", "send-hls-unavailable.json")
    invited = cb(
        "invite",
        "--as",
        "sender",
        "--session",
        "2e20ffff-0000-4000-8000-000000000002",
        "--json",
        stdin="please join",
    )
    assert invited.code == 0
    bellhop_routes.replay("send", "send-target-not-found.json")
    reping = cb("doctor", "--reping", "--json")
    assert (reping.code, reping.json()["repinged"], reping.json()["failed_receipts"]) == (0, 1, [])
    assert rows("SELECT ping_state FROM invitations") == [("failed",)]


@pytest.mark.parametrize("bound_to", [None, "s1"])
def test_exact_opencode_listed_ignores_same_named_agent(
    cb: Callboard, bellhop: FakeBellhop, bound_to: str | None
) -> None:
    _claim_opencode(cb, bellhop)
    other: dict[str, object] = {"session_id": "s1", "harness": "claude", "agent": OPENCODE_ROUTE}
    agents = [
        _opencode_agent(
            OPENCODE_ROUTE,
            configured=True,
            state="live" if bound_to else None,
            session_id=bound_to,
        )
    ]
    _inventories(bellhop, [_opencode_session(), *([other] if bound_to else [])], agents)
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert payload["routes"] == [{"handle": "oc", "route": OPENCODE_ROUTE, "status": "listed"}]
    assert payload["unresolved"] == []
    assert _statuses(payload)["routes"] == "ok"


@pytest.mark.parametrize("bound_to", [None, "s1"])
def test_unlisted_exact_opencode_never_infers_configured_from_same_named_agent(
    cb: Callboard, bellhop: FakeBellhop, bound_to: str | None
) -> None:
    _claim_opencode(cb, bellhop)
    other: dict[str, object] = {"session_id": "s1", "harness": "claude", "agent": OPENCODE_ROUTE}
    agents = [
        _opencode_agent(
            OPENCODE_ROUTE,
            configured=True,
            state="live" if bound_to else None,
            session_id=bound_to,
        )
    ]
    _inventories(bellhop, [other] if bound_to else [], agents)
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert payload["routes"] == [{"handle": "oc", "route": OPENCODE_ROUTE, "status": "not_listed"}]
    assert payload["unresolved"] == [{"handle": "oc", "route": OPENCODE_ROUTE}]
    assert _statuses(payload)["routes"] == "warn"


@pytest.mark.parametrize("state", ["failed", "starting"])
def test_non_live_agent_binding_does_not_conflict_with_exact_opencode_session(
    cb: Callboard, bellhop: FakeBellhop, state: str
) -> None:
    _claim_opencode(cb, bellhop)
    _inventories(
        bellhop,
        [_opencode_session()],
        [_opencode_agent("enki", configured=True, state=state, session_id=OPENCODE_ROUTE)],
    )
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert payload["routes"] == [{"handle": "oc", "route": OPENCODE_ROUTE, "status": "listed"}]
    assert _statuses(payload)["routes"] == "ok"


def test_opencode_route_without_native_provenance_uses_ordinary_classification(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("legacy", OPENCODE_ROUTE))
    _inventories(bellhop, [], [_opencode_agent(OPENCODE_ROUTE, configured=True)])
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert payload["routes"] == [
        {"handle": "legacy", "route": OPENCODE_ROUTE, "status": "configured"}
    ]
    assert _statuses(payload)["routes"] == "ok"


@pytest.mark.parametrize(
    ("sessions", "agents", "session_warnings", "agent_warnings"),
    [
        ([_opencode_session(agent="enki")], [], (), ()),
        (
            [_opencode_session(agent=OPENCODE_ROUTE)],
            [_opencode_agent(OPENCODE_ROUTE, state="live", session_id=OPENCODE_ROUTE)],
            (),
            (),
        ),
        ([_opencode_session(harness="codex")], [], (), ()),
        ([_opencode_session(harness=123)], [], (), ()),
        ([{"session_id": OPENCODE_ROUTE, "agent": None}], [], (), ()),
        (
            [_opencode_session()],
            [_opencode_agent("enki", state="live", session_id=OPENCODE_ROUTE)],
            (),
            (),
        ),
        ([], [_opencode_agent("enki", state="live", session_id=OPENCODE_ROUTE)], (), ()),
        ([_opencode_session(), _opencode_session()], [], (), ()),
        ([], [_opencode_agent(OPENCODE_ROUTE, configured=True)], ("incomplete snapshot",), ()),
        ([_opencode_session()], [], ("incomplete snapshot",), ()),
        ([_opencode_session()], [], (), ("incomplete discovery",)),
        (
            [_opencode_session()],
            [{"agent": "enki", "configured": True, "binding": {"state": "starting"}}],
            (),
            (),
        ),
        (
            [_opencode_session()],
            [
                {
                    "agent": "enki",
                    "configured": True,
                    "binding": {"state": "starting", "session_id": ""},
                }
            ],
            (),
            (),
        ),
        (
            [_opencode_session()],
            [
                {
                    "agent": "enki",
                    "configured": True,
                    "binding": {"state": "starting", "session_id": 123},
                }
            ],
            (),
            (),
        ),
        (
            [_opencode_session()],
            [
                _opencode_agent("enki", state="live", session_id=OPENCODE_ROUTE),
                {"agent": "", "configured": True, "binding": None},
            ],
            (),
            (),
        ),
    ],
    ids=[
        "other-agent",
        "same-named-agent",
        "other-harness",
        "non-string-harness",
        "missing-harness",
        "live-agent-claim",
        "absent-but-claimed",
        "duplicate-session-id",
        "incomplete-sessions-absent",
        "incomplete-sessions-present",
        "incomplete-agents",
        "starting-missing-session-id",
        "starting-empty-session-id",
        "starting-non-string-session-id",
        "malformed-agent-row-with-live-claim",
    ],
)
def test_exact_opencode_contradictory_or_unverified_inventory_is_unknown_and_warns(
    cb: Callboard,
    bellhop: FakeBellhop,
    sessions: list[dict[str, object]],
    agents: list[dict[str, object]],
    session_warnings: tuple[str, ...],
    agent_warnings: tuple[str, ...],
) -> None:
    _claim_opencode(cb, bellhop)
    _inventories(
        bellhop,
        sessions,
        agents,
        session_warnings=session_warnings,
        agent_warnings=agent_warnings,
    )
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert payload["routes"] == [{"handle": "oc", "route": OPENCODE_ROUTE, "status": "unknown"}]
    assert payload["unresolved"] == []
    assert _statuses(payload)["routes"] == "warn"


@pytest.mark.parametrize("failing", ["agents", "sessions"])
def test_exact_opencode_is_unknown_when_either_inventory_exits_nonzero(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    _claim_opencode(cb, bellhop)
    _inventories(bellhop, [_opencode_session()], [_opencode_agent(OPENCODE_ROUTE, configured=True)])
    monkeypatch.setenv(f"FAKE_BELLHOP_{failing.upper()}_EXIT", "1")
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert payload["routes"] == [{"handle": "oc", "route": OPENCODE_ROUTE, "status": "unknown"}]
    assert payload["unresolved"] == []
    assert _statuses(payload)["routes"] == "warn"


def test_duplicate_session_ids_warn_and_exclude_duplicates_from_positive_and_absent_routes(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    sessions_fixture = json.loads(
        (Path(__file__).parent / "contract" / "sessions.json").read_text()
    )
    sessions_fixture["sessions"].append(
        {
            "session_id": "2e2042a9-937c-4e03-ba25-74b5ba14a58f",
            "harness": "claude",
            "agent": None,
        }
    )
    bellhop.respond("sessions", sessions_fixture)
    bellhop.replay("agents", "agents.json")
    seed(
        ("dup_sess", "2e2042a9-937c-4e03-ba25-74b5ba14a58f"),
        ("dup_alias", "scribe"),
        ("unique_sess", "2e20ffff-0000-4000-8000-000000000002"),
        ("sleeper", "nanna"),
        ("gone", "missing-route"),
    )
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert {row["handle"]: row["status"] for row in payload["routes"]} == {
        "dup_alias": "unknown",
        "dup_sess": "unknown",
        "gone": "unknown",
        "sleeper": "configured",
        "unique_sess": "listed",
    }
    assert payload["unresolved"] == []
    assert payload["checks"][3] == {
        "name": "routes",
        "status": "warn",
        "detail": "cannot check routes; bellhop sessions returned duplicate session ids",
    }


def test_mixed_not_listed_and_unverified_routes_warns_without_claiming_ok(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _claim_opencode(cb, bellhop)
    seed(("gone", "missing-route"))
    _inventories(bellhop, [_opencode_session(harness="codex")], [])
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert {row["handle"]: row["status"] for row in payload["routes"]} == {
        "gone": "not_listed",
        "oc": "unknown",
    }
    assert payload["unresolved"] == [{"handle": "gone", "route": "missing-route"}]
    assert _statuses(payload)["routes"] == "warn"
    assert "not listed" in payload["checks"][3]["detail"]
    assert "could not be verified" in payload["checks"][3]["detail"]


def test_old_bellhop_without_harness_keeps_ordinary_routes_listed(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("ordinary", "2e20ffff-0000-4000-8000-000000000002"))
    _inventories(
        bellhop, [{"session_id": "2e20ffff-0000-4000-8000-000000000002", "agent": None}], []
    )
    result = cb("doctor", "--json")
    payload = result.json()
    assert result.code == 0
    assert payload["routes"] == [
        {
            "handle": "ordinary",
            "route": "2e20ffff-0000-4000-8000-000000000002",
            "status": "listed",
        }
    ]
    assert _statuses(payload)["routes"] == "ok"


def test_reping_skips_on_broken_config_without_sending_via_fallback(
    cb: Callboard, bellhop_routes: FakeBellhop
) -> None:
    seed(("sender", None), ("enki", "enki"))
    bellhop_routes.replay("send", "send-confirmed.json")
    sent_confirmed = cb("--as", "sender", "dm", "enki", "will be deleted", "--json")
    assert sent_confirmed.code == 0
    confirmed_id = sent_confirmed.json()["message"]["id"]

    bellhop_routes.replay("send", "send-hls-unavailable.json")
    sent_pending = cb("--as", "sender", "dm", "enki", "pending retry", "--json")
    assert sent_pending.code == 0
    bellhop_routes.replay("status", "status-confirmed.json")
    deleted = cb("admin", "delete", confirmed_id, "--acknowledge-operator", "--no-reason", "--json")
    assert deleted.code == 0, deleted.err
    assert rows(
        "SELECT notice FROM deletion_recipients WHERE message_id = ? AND recipient = 'enki'",
        confirmed_id,
    ) == [("uncertain",)]

    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('ping_command = "bellhop"\n', encoding="utf-8")

    bellhop_routes.replay("send", "send-pending.json")
    sends_before = len([call for call in bellhop_routes.calls() if call[0] == "send"])
    statuses_before = len([call for call in bellhop_routes.calls() if call[0] == "status"])
    receipts_before = rows("SELECT * FROM receipts ORDER BY message_id, recipient")
    notices_before = rows("SELECT * FROM deletion_recipients ORDER BY message_id, recipient")

    result = cb("doctor", "--reping", "--json")
    payload = result.json()
    assert result.code == 1
    assert payload["error"] == {"code": "doctor_failed", "message": "1 check failed: config"}
    assert _statuses(payload) == {
        "data_dir": "ok",
        "store": "ok",
        "bellhop": "ok",
        "routes": "ok",
        "config": "fail",
    }
    assert (payload["repinged"], payload["deletion_notices"], payload["warnings"]) == (
        None,
        None,
        [],
    )
    assert len([call for call in bellhop_routes.calls() if call[0] == "send"]) == sends_before
    assert len([call for call in bellhop_routes.calls() if call[0] == "status"]) == statuses_before
    assert rows("SELECT * FROM receipts ORDER BY message_id, recipient") == receipts_before
    assert (
        rows("SELECT * FROM deletion_recipients ORDER BY message_id, recipient") == notices_before
    )

    text = cb("doctor", "--reping")
    assert text.code == 1
    assert "reping skipped; config check is not ok" in text.out.splitlines()


def test_reping_skips_when_bellhop_missing_from_path_without_mutating_store(cb: Callboard) -> None:
    seed(("sender", None), ("enki", "enki"))
    assert cb("--as", "sender", "dm", "enki", "pending retry").code == 0
    assert cb("--as", "enki", "away", "offline").code == 0
    receipts_before = rows("SELECT * FROM receipts ORDER BY message_id, recipient")

    result = cb("doctor", "--reping", "--json")
    payload = result.json()
    assert result.code == 1
    assert payload["error"] == {"code": "doctor_failed", "message": "1 check failed: bellhop"}
    assert _statuses(payload)["bellhop"] == "fail"
    assert (payload["repinged"], payload["deletion_notices"], payload["warnings"]) == (
        None,
        None,
        [],
    )
    assert rows("SELECT * FROM receipts ORDER BY message_id, recipient") == receipts_before

    text = cb("doctor", "--reping")
    assert text.code == 1
    assert "reping skipped; bellhop check is not ok" in text.out.splitlines()


@pytest.mark.parametrize(
    ("kind", "expected_suffix"),
    [
        ("missing", "not found"),
        ("broken_symlink", "not found"),
        ("non_executable", "is not executable"),
        ("directory", "is a directory"),
        ("fifo", "is not a regular file"),
    ],
)
def test_reping_skips_on_unusable_explicit_ping_command_path(
    cb: Callboard, tmp_path: Path, kind: str, expected_suffix: str
) -> None:
    seed(("sender", None), ("enki", "enki"))
    assert cb("--as", "sender", "dm", "enki", "pending retry").code == 0
    target = tmp_path / f"bellhop-{kind}"
    if kind == "broken_symlink":
        target.symlink_to(tmp_path / "does-not-exist")
    elif kind == "non_executable":
        target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        target.chmod(0o644)
    elif kind == "directory":
        target.mkdir()
    elif kind == "fifo":
        os.mkfifo(target, 0o755)
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"ping_command = [{json.dumps(str(target))}]\n", encoding="utf-8")

    result = cb("doctor", "--reping", "--json")
    payload = result.json()
    assert result.code == 1
    assert _statuses(payload)["config"] == "ok"
    assert payload["checks"][2] == {
        "name": "bellhop",
        "status": "fail",
        "detail": f"{target} {expected_suffix}",
    }
    assert (payload["repinged"], payload["deletion_notices"], payload["warnings"]) == (
        None,
        None,
        [],
    )

    text = cb("doctor", "--reping")
    assert text.code == 1
    assert "reping skipped; bellhop check is not ok" in text.out.splitlines()


def test_check_bellhop_reports_unreadable_parent_and_nul_byte(
    cb: Callboard, tmp_path: Path
) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    target = locked / "bellhop"
    target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target.chmod(0o755)
    locked.chmod(0o000)
    try:
        assert check_bellhop(caller_for((str(target),), os.environ, 20.0)) == Check(
            "bellhop", "fail", f"cannot access {target}: Permission denied"
        )
    finally:
        locked.chmod(0o700)

    seed(("enki", "enki"))
    nul_path = f"{tmp_path}/bell\x00hop"
    cfg = config_path(os.environ)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f"ping_command = [{json.dumps(nul_path)}]\n", encoding="utf-8")
    result = cb("doctor", "--reping", "--json")
    payload = result.json()
    assert result.code == 1
    assert payload["checks"][2]["status"] == "fail"
    assert payload["checks"][2]["detail"].startswith(f"cannot access {nul_path}: ")
    assert payload["checks"][3]["status"] == "warn"
    assert payload["routes"] == [{"handle": "enki", "route": "enki", "status": "unknown"}]
    assert (payload["repinged"], payload["deletion_notices"]) == (None, None)


def test_reping_reports_multiple_failed_prerequisites_on_current_store(cb: Callboard) -> None:
    seed(("sender", None), ("enki", "enki"))
    cfg = config_path(os.environ)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('ping_command = "bellhop"\n', encoding="utf-8")
    result = cb("doctor", "--reping", "--json")
    payload = result.json()
    assert result.code == 1
    assert payload["error"] == {
        "code": "doctor_failed",
        "message": "2 checks failed: bellhop, config",
    }
    assert (payload["repinged"], payload["deletion_notices"], payload["warnings"]) == (
        None,
        None,
        [],
    )

    text = cb("doctor", "--reping")
    assert text.code == 1
    assert "reping skipped; bellhop, config checks are not ok" in text.out.splitlines()


def test_reping_does_not_upgrade_older_store_when_config_fails_with_working_bellhop(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    version = len(MIGRATIONS) - 1
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:version])
        join_participant(conn, "enki", "human", None, CLOCK)
        join_participant(conn, "nanna", "agent", "sess-nanna", CLOCK)
        conversation = ensure_dm(conn, "enki", "nanna", CLOCK)
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_ffffffffffff', ?, 'enki', 'legacy body', ?)",
            (conversation, CLOCK),
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
            " VALUES ('cb_ffffffffffff', 'nanna', 'idle', 'pending', 1)"
        )
    cfg = config_path(os.environ)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('ping_command = "bellhop"\n', encoding="utf-8")

    result = cb("doctor", "--reping", "--json")
    payload = result.json()
    assert result.code == 1
    assert _statuses(payload)["bellhop"] == "ok"
    assert _statuses(payload)["config"] == "fail"
    assert _statuses(payload)["store"] == "warn"
    assert (payload["repinged"], payload["deletion_notices"]) == (None, None)
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [(str(version),)]

    text = cb("doctor", "--reping")
    assert text.code == 1
    assert "reping skipped; store, config checks are not ok" in text.out.splitlines()


def test_reping_does_not_upgrade_older_store_when_config_or_bellhop_fails(
    cb: Callboard,
) -> None:
    version = len(MIGRATIONS) - 1
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:version])
        join_participant(conn, "enki", "human", None, CLOCK)
        join_participant(conn, "nanna", "agent", "sess-nanna", CLOCK)
        conversation = ensure_dm(conn, "enki", "nanna", CLOCK)
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_ffffffffffff', ?, 'enki', 'legacy body', ?)",
            (conversation, CLOCK),
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline)"
            " VALUES ('cb_ffffffffffff', 'nanna', 'idle', 'pending', 1)"
        )

    missing_bellhop = cb("doctor", "--reping")
    assert missing_bellhop.code == 1
    assert "reping skipped; store, bellhop checks are not ok" in missing_bellhop.out.splitlines()
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [(str(version),)]

    cfg = config_path(os.environ)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('ping_command = "bellhop"\n', encoding="utf-8")
    broken_both = cb("doctor", "--reping", "--json")
    assert broken_both.code == 1
    assert _statuses(broken_both.json())["store"] == "warn"
    assert (broken_both.json()["repinged"], broken_both.json()["deletion_notices"]) == (None, None)
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [(str(version),)]


def test_reping_skips_absent_store_with_clear_reason(cb: Callboard, bellhop: FakeBellhop) -> None:
    result = cb("doctor", "--reping")
    assert result.code == 0
    assert "reping skipped; store check is not ok" in result.out.splitlines()
