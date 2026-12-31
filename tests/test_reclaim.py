import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard import bellhop_client, identity
from callboard.errors import CallboardError
from callboard.models import BellhopSession, RosterEntry
from callboard.paths import config_path, store_path
from callboard.store import (
    MIGRATIONS,
    Session,
    binding_guard,
    connect,
    join_participant,
    migrate,
    open_store,
    replace_peer_snapshot,
)
from helpers import CLOCK, Callboard, FakeBellhop, rows, seed

OLD = "11111111-1111-4111-8111-111111111111"
NEW = "2e20ffff-0000-4000-8000-000000000002"
AGY = "ec6cd418-25bd-4bc1-a160-3e884ed7664b"
OPENCODE = "ses_d3f46b477ffeeADQSrdcZDDo7w"


def configure(text: str = 'auto_reclaim_handles = ["desk"]\n') -> None:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def enroll(handle: str, route: str) -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, handle, "agent", route, CLOCK, Session(native_route=route))


@pytest.fixture
def inventory(bellhop_routes: FakeBellhop) -> FakeBellhop:
    bellhop_routes.replay("whoami", "whoami-no-agent.json")
    return bellhop_routes


def test_designated_missing_session_reclaims_and_rings_new_route(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    enroll("desk", OLD)
    seed(("sender", None))
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)
    assert result.json()["previous"]["route"] == OLD
    assert inventory.calls() == [
        ["whoami", "--json"],
        ["sessions", "--json", "--read-only", "--no-probe"],
        ["agents", "--json", "--read-only"],
    ]
    inventory.replay("send", "send-pending.json")
    assert cb("--as", "sender", "dm", "desk", "hello").code == 0
    assert [call[1] for call in inventory.calls() if call[0] == "send"] == [NEW]


def antigravity_row() -> dict[str, Any]:
    return {"session_id": AGY, "harness": "antigravity", "agent": None, "reachable": True}


def test_antigravity_session_reclaims_its_handle(cb: Callboard, inventory: FakeBellhop) -> None:
    configure()
    enroll("desk", OLD)
    fixture = Path(__file__).parent / "contract"
    whoami = json.loads((fixture / "whoami-no-agent.json").read_text())
    sessions = json.loads((fixture / "sessions.json").read_text())
    whoami["session"].update(session_id=AGY, harness="antigravity")
    sessions["sessions"].append(antigravity_row())
    inventory.respond("whoami", whoami)
    inventory.respond("sessions", sessions)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, AGY)


def test_listed_antigravity_session_leaves_reclaim_working(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    enroll("desk", OLD)
    sessions = json.loads((Path(__file__).parent / "contract" / "sessions.json").read_text())
    sessions["sessions"].append(antigravity_row())
    inventory.respond("sessions", sessions)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)


def identity_case(
    mode: str,
    inventory: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    whoami: dict[str, Any],
    sessions: dict[str, Any],
    handle: str,
) -> None:
    if mode == "named_claimant":
        inventory.replay("whoami", "whoami.json")
    elif mode == "whoami_nonzero":
        monkeypatch.setenv("FAKE_BELLHOP_WHOAMI_EXIT", "1")
    elif mode == "whoami_missing_agent":
        del whoami["session"]["agent"]
        inventory.respond("whoami", whoami)
    elif mode == "whoami_invalid_agent":
        whoami["session"]["agent"] = 42
        inventory.respond("whoami", whoami)
    elif mode == "whoami_warning":
        whoami["warnings"] = ["incomplete discovery"]
        inventory.respond("whoami", whoami)
    elif mode == "ambiguous_claimant":
        sessions["sessions"].append({"session_id": NEW, "agent": None, "harness": "codex"})
    elif mode == "pruned":
        with closing(open_store(store_path(os.environ))) as conn:
            conn.execute("UPDATE participants SET pruned_at = ? WHERE handle = ?", (CLOCK, handle))


@pytest.mark.parametrize(
    "mode",
    [
        "default",
        "other_handle",
        "listed",
        "partial",
        "nonzero",
        "agents_nonzero",
        "malformed",
        "unlisted_claimant",
        "old_cli",
        "bad_old",
        "configured_handle",
        "configured_claimant",
        "configured_old",
        "configured_starting",
        "failed_binding_missing_id",
        "old_alias",
        "new_alias",
        "claimant_bound_alias",
        "session_old_alias",
        "session_new_alias",
        "duplicate_agent",
        "named_claimant",
        "whoami_nonzero",
        "whoami_missing_agent",
        "whoami_invalid_agent",
        "whoami_warning",
        "ambiguous_claimant",
        "pruned",
    ],
)
def test_reclaim_fails_closed(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "other_handle":
        configure('auto_reclaim_handles = ["other"]\n')
    elif mode != "default":
        configure(
            'auto_reclaim_handles = ["nanna"]\n'
            if mode == "configured_handle"
            else 'auto_reclaim_handles = ["desk"]\n'
        )
    handle = "nanna" if mode == "configured_handle" else "desk"
    enroll(handle, "old-route" if mode == "bad_old" else OLD)
    fixture = Path(__file__).parent / "contract"
    sessions = json.loads((fixture / "sessions.json").read_text())
    agents = json.loads((fixture / "agents.json").read_text())
    whoami = json.loads((fixture / "whoami-no-agent.json").read_text())
    if mode == "listed":
        sessions["sessions"].append(
            {"session_id": OLD, "agent": None, "harness": "codex", "reachable": False}
        )
    elif mode == "partial":
        sessions["warnings"] = ["incomplete discovery"]
    elif mode == "nonzero":
        monkeypatch.setenv("FAKE_BELLHOP_SESSIONS_EXIT", "1")
    elif mode == "agents_nonzero":
        monkeypatch.setenv("FAKE_BELLHOP_AGENTS_EXIT", "1")
    elif mode == "malformed":
        sessions["sessions"] = [{"session_id": NEW}]
    elif mode == "unlisted_claimant":
        sessions["sessions"] = [row for row in sessions["sessions"] if row["session_id"] != NEW]
    elif mode == "old_cli":
        monkeypatch.setenv("FAKE_BELLHOP_OLD_INVENTORY", "1")
    elif mode == "configured_claimant":
        agents["agents"][0]["binding"]["session_id"] = NEW
    elif mode == "configured_old":
        agents["agents"][0]["binding"]["session_id"] = OLD
    elif mode in {"configured_starting", "failed_binding_missing_id"}:
        agents["agents"][0]["binding"] = (
            {"state": "starting", "session_id": None}
            if mode == "configured_starting"
            else {"state": "failed"}
        )
    elif mode == "duplicate_agent":
        agents["agents"].append(agents["agents"][0])
    elif mode in {"session_old_alias", "session_new_alias"}:
        sessions["sessions"][0]["agent"] = OLD if mode == "session_old_alias" else NEW
    elif mode in {"old_alias", "new_alias", "claimant_bound_alias"}:
        alias = OLD if mode == "old_alias" else NEW if mode == "new_alias" else "alias"
        bound = NEW if mode == "claimant_bound_alias" else "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
        agents["agents"].append(
            {"agent": alias, "configured": False, "binding": {"state": "live", "session_id": bound}}
        )
    identity_case(mode, inventory, monkeypatch, whoami, sessions, handle)
    inventory.respond("sessions", sessions)
    inventory.respond("agents", agents)
    before = rows("SELECT handle, kind, route, pruned_at FROM participants")
    result = cb("join", handle, "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT handle, kind, route, pruned_at FROM participants") == before


def test_reclaim_compare_rejects_changed_binding() -> None:
    enroll("desk", OLD)
    with closing(open_store(store_path(os.environ))) as conn:
        revision, _ = binding_guard(conn, "desk")
        join_participant(conn, "desk", "agent", NEW, CLOCK, Session(replace_route=OLD))
        with pytest.raises(CallboardError, match="changed while checking"):
            join_participant(
                conn,
                "desk",
                "agent",
                OLD,
                CLOCK,
                Session(reclaim_route=OLD, reclaim_revision=revision),
            )
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(NEW,)]


def test_changed_binding_between_inventory_and_transaction_is_refused(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure()
    enroll("desk", OLD)
    other = "22222222-2222-4222-8222-222222222222"

    def compete(*_args: object) -> bool:
        with closing(open_store(store_path(os.environ))) as conn:
            join_participant(conn, "desk", "agent", other, CLOCK, Session(replace_route=OLD))
        return True

    monkeypatch.setattr("callboard.cli.commands.reclaimable", compete)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert (result.json()["current_route"], result.json()["expected_route"]) == (other, OLD)
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(other,)]


def test_invalid_config_refuses_join_without_creating_store(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure('auto_reclaim_handles = ["*"]\n')
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == (2, "invalid_config")
    assert not store_path(os.environ).exists()


def test_same_route_and_explicit_replacement_skip_reclaim_inventory(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    seed(("desk", NEW))
    assert cb("join", "desk", "--json").code == 0
    assert inventory.calls() == [["whoami", "--json"]]
    seed(("desk", OLD), replace_route=NEW)
    assert cb("join", "desk", "--replace-route", OLD, "--json").code == 0
    assert inventory.calls() == [["whoami", "--json"], ["whoami", "--json"]]


@pytest.mark.parametrize("screening_v4", [False, True])
def test_legacy_store_requires_explicit_enrollment(
    cb: Callboard, inventory: FakeBellhop, screening_v4: bool
) -> None:
    configure()
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrations = (*MIGRATIONS[:3], MIGRATIONS[4]) if screening_v4 else MIGRATIONS[:1]
        migrate(conn, migrations)
        conn.execute("INSERT INTO participants VALUES ('desk', 'agent', ?, ?)", (OLD, CLOCK))
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [(str(len(migrations)),)]
    result = cb("join", "desk", "--replace-route", OLD, "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(NEW,)]
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'desk'") == [(NEW,)]


def test_failed_binding_with_null_session_is_valid(cb: Callboard, inventory: FakeBellhop) -> None:
    configure()
    enroll("desk", OLD)
    fixture = Path(__file__).parent / "contract" / "agents.json"
    agents = json.loads(fixture.read_text())
    agents["agents"][0]["binding"] = {"state": "failed", "session_id": None}
    inventory.respond("agents", agents)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)


def test_stale_explicit_replacement_never_auto_reclaims(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    enroll("desk", OLD)
    result = cb("join", "desk", "--replace-route", "wrong", "--json")
    assert (result.code, result.json()["current_route"]) == (1, OLD)
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(OLD,)]
    assert inventory.calls() == [["whoami", "--json"]]


@pytest.mark.parametrize(
    "mode",
    [
        "whoami_bool",
        "sessions_bool",
        "agents_bool",
        "unconfigured_unbound",
        "harness_mismatch",
        "whoami_missing_harness",
        "whoami_unknown_harness",
        "sessions_missing_harness",
        "sessions_unknown_harness",
    ],
)
def test_reclaim_rejects_contradictory_evidence(
    cb: Callboard, inventory: FakeBellhop, mode: str
) -> None:
    configure()
    enroll("desk", OLD)
    fixture = Path(__file__).parent / "contract"
    whoami = json.loads((fixture / "whoami-no-agent.json").read_text())
    sessions = json.loads((fixture / "sessions.json").read_text())
    agents = json.loads((fixture / "agents.json").read_text())
    claimant = next(row for row in sessions["sessions"] if row["session_id"] == NEW)
    if mode == "whoami_bool":
        whoami["schema_version"] = True
    elif mode == "sessions_bool":
        sessions["schema_version"] = True
    elif mode == "agents_bool":
        agents["schema_version"] = True
    elif mode == "unconfigured_unbound":
        agents["agents"].append({"agent": "orphan", "configured": False, "binding": None})
    elif mode == "harness_mismatch":
        claimant["harness"] = "pi"
    elif mode == "whoami_missing_harness":
        del whoami["session"]["harness"]
    elif mode == "whoami_unknown_harness":
        whoami["session"]["harness"] = "unknown"
    elif mode == "sessions_missing_harness":
        del claimant["harness"]
    elif mode == "sessions_unknown_harness":
        claimant["harness"] = "unknown"
    inventory.respond("whoami", whoami)
    inventory.respond("sessions", sessions)
    inventory.respond("agents", agents)
    result = cb("join", "desk", "--json")
    assert result.code != 0
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(OLD,)]


def test_refused_inventory_reports_current_binding_without_retry(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure()
    enroll("desk", OLD)
    other = "22222222-2222-4222-8222-222222222222"
    calls: list[int] = []

    def compete(*_args: object) -> bool:
        calls.append(1)
        with closing(open_store(store_path(os.environ))) as conn:
            join_participant(conn, "desk", "agent", other, CLOCK, Session(replace_route=OLD))
        return False

    monkeypatch.setattr("callboard.cli.commands.reclaimable", compete)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["current_route"]) == (1, other)
    assert calls == [1]
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(other,)]


@pytest.mark.parametrize("change", ["route", "prune", "delete", "displace", "rename"])
def test_reclaim_rejects_binding_changed_then_restored(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    configure()
    enroll("desk", OLD)
    other = "22222222-2222-4222-8222-222222222222"

    def compete(*_args: object) -> bool:
        with closing(open_store(store_path(os.environ))) as conn:
            if change == "route":
                conn.execute("UPDATE participants SET route = ? WHERE handle = 'desk'", (other,))
                conn.execute("UPDATE participants SET route = ? WHERE handle = 'desk'", (OLD,))
            elif change == "prune":
                conn.execute(
                    "UPDATE participants SET pruned_at = ? WHERE handle = 'desk'", (CLOCK,)
                )
                conn.execute("UPDATE participants SET pruned_at = NULL WHERE handle = 'desk'")
            elif change == "delete":
                conn.execute("DELETE FROM participants WHERE handle = 'desk'")
                conn.execute(
                    "INSERT INTO participants (handle, kind, route, created_at) VALUES ('desk', 'agent', ?, ?)",
                    (OLD, CLOCK),
                )
            elif change == "rename":
                conn.execute("UPDATE participants SET handle = 'renamed' WHERE handle = 'desk'")
                conn.execute("UPDATE participants SET handle = 'desk' WHERE handle = 'renamed'")
            else:
                join_participant(conn, "other", "agent", OLD, CLOCK)
                conn.execute("UPDATE participants SET route = ? WHERE handle = 'desk'", (OLD,))
            join_participant(conn, "desk", "agent", OLD, CLOCK, Session(native_route=OLD))
        return True

    monkeypatch.setattr("callboard.cli.commands.reclaimable", compete)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["current_route"]) == (1, OLD)
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(OLD,)]


def test_reclaim_refuses_when_the_holder_renews_in_the_same_second_during_the_check(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure()
    enroll("desk", OLD)

    def renew(*_args: object) -> bool:
        enroll("desk", OLD)
        return True

    monkeypatch.setattr("callboard.cli.commands.reclaimable", renew)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert (result.json()["current_route"], result.json()["expected_route"]) == (OLD, OLD)
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(OLD,)]


def test_reclaim_works_after_an_earlier_renewal_of_the_same_route(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    enroll("desk", OLD)
    enroll("desk", OLD)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)


def test_unrelated_activity_does_not_invalidate_reclaim(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure()
    enroll("desk", OLD)
    seed(("other", None))

    def activity(*_args: object) -> bool:
        with closing(open_store(store_path(os.environ))) as conn:
            conn.execute("UPDATE participants SET last_active_at = 'later' WHERE handle = 'desk'")
            conn.execute("UPDATE participants SET route = 'other-route' WHERE handle = 'other'")
        return True

    monkeypatch.setattr("callboard.cli.commands.reclaimable", activity)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)


def test_legacy_same_route_join_enrolls_without_guessing(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    seed(("desk", OLD))
    before = cb("doctor", "--reclaim-handle", "desk", "--json").json()["reclaim"]
    assert (before["designated"], before["provenance"], before["eligibility"]) == (
        True,
        "unverified",
        "ineligible",
    )
    fixture = Path(__file__).parent / "contract" / "whoami-no-agent.json"
    whoami = json.loads(fixture.read_text())
    whoami["session"]["session_id"] = OLD
    inventory.respond("whoami", whoami)
    assert cb("join", "desk", "--json").code == 0
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'desk'") == [(OLD,)]
    inventory.replay("whoami", "whoami-no-agent.json")
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)


@pytest.mark.parametrize("mode", ["named_uuid", "warning", "missing_agent"])
def test_same_route_requires_verified_unnamed_identity_for_enrollment(
    cb: Callboard, inventory: FakeBellhop, mode: str
) -> None:
    configure()
    seed(("desk", OLD))
    fixture = Path(__file__).parent / "contract" / "whoami-no-agent.json"
    whoami = json.loads(fixture.read_text())
    whoami["session"]["session_id"] = OLD
    if mode == "named_uuid":
        whoami["session"]["agent"] = OLD
    elif mode == "warning":
        whoami["warnings"] = ["incomplete discovery"]
    else:
        del whoami["session"]["agent"]
    inventory.respond("whoami", whoami)
    assert cb("join", "desk", "--json").code == 0
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'desk'") == [(None,)]


def test_inspection_is_read_only_without_a_store(cb: Callboard) -> None:
    configure()
    result = cb("doctor", "--reclaim-handle", "desk", "--json")
    assert result.json()["reclaim"] == {
        "handle": "desk",
        "designated": True,
        "provenance": "no_binding",
        "eligibility": "ineligible",
        "reason": "no binding",
    }
    assert not store_path(os.environ).exists()
    for flag in ("--reping", "--prune"):
        assert cb("doctor", "--reclaim-handle", "desk", flag, "--json").code == 2
        assert not store_path(os.environ).exists()


def test_inspection_retains_enrollment_when_bellhop_is_unavailable(cb: Callboard) -> None:
    configure()
    enroll("desk", OLD)
    before = rows("SELECT * FROM binding_guard ORDER BY handle")
    result = cb("doctor", "--reclaim-handle", "desk", "--json")
    entry = result.json()["reclaim"]
    assert (entry["designated"], entry["provenance"], entry["eligibility"]) == (
        True,
        "enrolled",
        "unknown",
    )
    assert rows("SELECT * FROM binding_guard ORDER BY handle") == before


def test_inspection_reports_candidate_without_ringing(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    enroll("desk", OLD)
    before = rows("SELECT * FROM binding_guard ORDER BY handle")
    result = cb("doctor", "--reclaim-handle", "desk", "--json")
    entry = result.json()["reclaim"]
    assert (entry["designated"], entry["provenance"], entry["eligibility"]) == (
        True,
        "enrolled",
        "unknown",
    )
    assert entry["reason"] == "claimant identity cannot be established read-only"
    assert rows("SELECT * FROM binding_guard ORDER BY handle") == before
    assert inventory.calls() == []


def test_inspection_does_not_migrate_legacy_store(cb: Callboard) -> None:
    configure()
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:1])
        conn.execute("INSERT INTO participants VALUES ('desk', 'agent', ?, ?)", (OLD, CLOCK))
        before = list(conn.iterdump())
    entry = cb("doctor", "--reclaim-handle", "desk", "--json").json()["reclaim"]
    assert (entry["designated"], entry["provenance"], entry["eligibility"]) == (
        True,
        "unverified",
        "ineligible",
    )
    with closing(connect(path)) as conn:
        assert list(conn.iterdump()) == before


def test_older_binary_schema_gate_rejects_upgraded_store() -> None:
    enroll("desk", OLD)
    with (
        closing(open_store(store_path(os.environ))) as conn,
        pytest.raises(CallboardError) as caught,
    ):
        migrate(conn, MIGRATIONS[:19])
    assert caught.value.code == "schema_too_new"
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(OLD,)]


def test_peer_roster_churn_does_not_create_binding_guards() -> None:
    enroll("desk", OLD)
    with closing(open_store(store_path(os.environ))) as conn:
        for name in ("one", "two", "three"):
            replace_peer_snapshot(
                conn, "shed", (RosterEntry(name, "agent"),), CLOCK, machine="studio"
            )
        replace_peer_snapshot(conn, "shed", (), CLOCK, machine="studio")
        assert [
            row[0] for row in conn.execute("SELECT handle FROM binding_guard ORDER BY handle")
        ] == ["desk"]


def test_displaced_null_route_has_no_binding(cb: Callboard) -> None:
    configure()
    enroll("desk", OLD)
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "other", "agent", OLD, CLOCK)
    entry = cb("doctor", "--reclaim-handle", "desk", "--json").json()["reclaim"]
    assert (entry["provenance"], entry["eligibility"], entry["reason"]) == (
        "no_binding",
        "ineligible",
        "no binding",
    )


def test_inspection_rejects_empty_as(cb: Callboard) -> None:
    for value in ("", "desk"):
        result = cb("--as", value, "doctor", "--reclaim-handle", "desk", "--json")
        assert (result.code, result.json()["error"]["code"]) == (2, "usage")
        assert not store_path(os.environ).exists()


def test_final_inventory_success_after_deadline_does_not_reclaim(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure()
    enroll("desk", OLD)
    before = rows("SELECT handle, route FROM participants ORDER BY handle")
    original_call = bellhop_client.call
    limits: list[float] = []

    def late(caller: Any, arguments: Any, **kwargs: Any) -> Any:
        if arguments[0] != "whoami":
            limits.append(kwargs["worst"])
        result = original_call(caller, arguments, **kwargs)
        if arguments[0] == "agents":
            monkeypatch.setattr(identity, "monotonic", lambda: caller.deadline)
        return result

    monkeypatch.setattr(identity, "call", late)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert limits == [0, 0]
    assert rows("SELECT handle, route FROM participants ORDER BY handle") == before


@pytest.mark.parametrize(
    ("session_id", "harness"),
    [("ses_example", "opencode"), ("fut_123", "future-harness")],
)
def test_reclaim_session_harnesses_accepts_unrelated_well_formed_harnesses(
    session_id: str, harness: str
) -> None:
    payload = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "sessions": [
            {"session_id": NEW, "agent": None, "harness": "pi", "reachable": True},
            {"session_id": session_id, "agent": None, "harness": harness, "reachable": True},
        ],
    }
    assert bellhop_client.reclaim_session_harnesses(payload) == {
        NEW: "pi",
        session_id: harness,
    }


@pytest.mark.parametrize(
    "extra_row",
    [
        {"session_id": "ses_example", "agent": None, "harness": "opencode", "reachable": True},
        {"session_id": "fut_123", "agent": None, "harness": "future-harness", "reachable": True},
    ],
)
def test_unrelated_new_harness_session_leaves_reclaim_working(
    cb: Callboard, inventory: FakeBellhop, extra_row: dict[str, Any]
) -> None:
    configure()
    enroll("desk", OLD)
    sessions = json.loads((Path(__file__).parent / "contract" / "sessions.json").read_text())
    sessions["sessions"].append(extra_row)
    inventory.respond("sessions", sessions)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)
    assert result.json()["previous"]["route"] == OLD


@pytest.mark.parametrize(
    "extra_rows",
    [
        [{"session_id": OLD, "agent": None, "harness": "opencode", "reachable": False}],
        [{"session_id": "ses_example", "agent": OLD, "harness": "opencode", "reachable": True}],
        [{"session_id": "ses_example", "agent": NEW, "harness": "opencode", "reachable": True}],
        [{"session_id": NEW, "agent": None, "harness": "opencode", "reachable": True}],
        [
            {"session_id": "ses_dup", "agent": None, "harness": "opencode", "reachable": True},
            {
                "session_id": "ses_dup",
                "agent": None,
                "harness": "future-harness",
                "reachable": True,
            },
        ],
        [{"session_id": "ses_bad", "agent": None, "reachable": True}],
        [{"session_id": "ses_bad", "agent": None, "harness": None, "reachable": True}],
        [{"session_id": "ses_bad", "agent": None, "harness": "", "reachable": True}],
        [{"session_id": "ses_bad", "agent": None, "harness": "   ", "reachable": True}],
        [{"session_id": "ses_bad", "agent": None, "harness": " opencode ", "reachable": True}],
        [{"session_id": "ses_bad", "agent": None, "harness": 42, "reachable": True}],
        [{"session_id": "ses_bad", "harness": "opencode", "reachable": True}],
    ],
)
def test_new_harness_collisions_and_malformed_rows_refuse_reclaim(
    cb: Callboard, inventory: FakeBellhop, extra_rows: list[dict[str, Any]]
) -> None:
    configure()
    enroll("desk", OLD)
    sessions = json.loads((Path(__file__).parent / "contract" / "sessions.json").read_text())
    sessions["sessions"].extend(extra_rows)
    inventory.respond("sessions", sessions)
    before = rows("SELECT handle, kind, route, pruned_at FROM participants")
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT handle, kind, route, pruned_at FROM participants") == before


@pytest.mark.parametrize(
    ("session_id", "harness", "expected_join_error"),
    [
        (NEW, "opencode", (3, "identity_not_found")),
        (NEW, "future-harness", (1, "handle_taken")),
    ],
)
def test_unsupported_claimant_harness_cannot_reclaim_or_claim_native(
    cb: Callboard,
    inventory: FakeBellhop,
    session_id: str,
    harness: str,
    expected_join_error: tuple[int, str],
) -> None:
    configure()
    enroll("desk", OLD)
    sessions = json.loads((Path(__file__).parent / "contract" / "sessions.json").read_text())
    sessions["sessions"] = [row for row in sessions["sessions"] if row["session_id"] != session_id]
    sessions["sessions"].append(
        {"session_id": session_id, "agent": None, "harness": harness, "reachable": True}
    )
    inventory.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {"session_id": session_id, "agent": None, "harness": harness},
        },
    )
    inventory.respond("sessions", sessions)
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == expected_join_error
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(OLD,)]

    native = cb("join", "other", "--native-session", session_id, "--json")
    assert (native.code, native.json()["error"]["code"]) == (3, "identity_not_found")
    assert rows("SELECT handle FROM participants WHERE handle = 'other'") == []


def test_reclaimable_rejects_unsupported_claimant_harness_directly(
    inventory: FakeBellhop,
) -> None:
    caller = bellhop_client.caller_for(("bellhop",), os.environ, 20.0)
    claimant = BellhopSession(NEW, None)
    assert identity.reclaimable(caller, "desk", OLD, claimant, "opencode") is False
    assert identity.reclaimable(caller, "desk", OLD, claimant, "future-harness") is False
    assert inventory.calls() == []


def test_opencode_cannot_reclaim_enrolled_uuid_handle(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    enroll("desk", OLD)
    inventory.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": OPENCODE,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT handle, route FROM participants") == [("desk", OLD)]
    assert inventory.calls() == [["whoami", "--json"]]


def test_opencode_ordinary_join_records_provenance_without_reclaim_eligibility(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    inventory.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": OPENCODE,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    result = cb("join", "desk", "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, OPENCODE)
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'desk'") == [(OPENCODE,)]
    diagnosis = cb("doctor", "--reclaim-handle", "desk", "--json").json()["reclaim"]
    assert (diagnosis["designated"], diagnosis["provenance"], diagnosis["eligibility"]) == (
        True,
        "unverified",
        "ineligible",
    )

    inventory.replay("whoami", "whoami-no-agent.json")
    calls_before = len(inventory.calls())
    reclaim_attempt = cb("join", "desk", "--json")
    assert (reclaim_attempt.code, reclaim_attempt.json()["error"]["code"]) == (1, "handle_taken")
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(OPENCODE,)]
    assert inventory.calls()[calls_before:] == [["whoami", "--json"]]


def test_reclaimable_rejects_opencode_harness_and_route(inventory: FakeBellhop) -> None:
    caller = bellhop_client.caller_for(("bellhop",), os.environ, 10.0)
    assert (
        identity.reclaimable(caller, "desk", OLD, BellhopSession(OPENCODE, None), "opencode")
        is False
    )
    assert (
        identity.reclaimable(caller, "desk", OPENCODE, BellhopSession(NEW, None), "codex") is False
    )
    assert inventory.calls() == []
