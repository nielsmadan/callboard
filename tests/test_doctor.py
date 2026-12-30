import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from callboard.cli.dispatch import run
from callboard.cli.doctor import Check, check_data_dir, check_store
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
    assert check_store(path) == (
        Check("store", "ok", f"schema version {current}, 0 participants"),
        [],
        [],
    )
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (current + 1,))
        conn.commit()
    assert check_store(path) == (
        Check(
            "store",
            "fail",
            f"schema version {current + 1} is newer than this callboard ({current})",
        ),
        [],
        [],
    )
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    assert check_store(empty) == (
        Check("store", "warn", f"schema version 0; migrates to {current} on next use"),
        [],
        [],
    )
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"definitely not sqlite" * 50)
    check, members, _ = check_store(corrupt)
    assert (check.status, members) == ("fail", [])
    assert check.detail.startswith(f"cannot read {corrupt}: ")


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
