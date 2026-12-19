import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard.errors import CallboardError
from callboard.paths import config_path, store_path
from callboard.store import MIGRATIONS, Session, connect, join_participant, migrate, open_store
from helpers import CLOCK, Callboard, FakeBellhop, rows, seed

OLD = "11111111-1111-4111-8111-111111111111"
NEW = "2e20ffff-0000-4000-8000-000000000002"


def configure(text: str = 'auto_reclaim_handles = ["desk"]\n') -> None:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def inventory(bellhop_routes: FakeBellhop) -> FakeBellhop:
    bellhop_routes.replay("whoami", "whoami-no-agent.json")
    return bellhop_routes


def test_designated_missing_session_reclaims_and_rings_new_route(
    cb: Callboard, inventory: FakeBellhop
) -> None:
    configure()
    seed(("desk", OLD), ("sender", None))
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
    seed((handle, "old-route" if mode == "bad_old" else OLD))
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
    seed(("desk", OLD))
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "desk", "agent", NEW, CLOCK, Session(replace_route=OLD))
        with pytest.raises(CallboardError, match="changed while checking"):
            join_participant(conn, "desk", "agent", OLD, CLOCK, Session(reclaim_route=OLD))
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(NEW,)]


def test_changed_binding_between_inventory_and_transaction_is_refused(
    cb: Callboard, inventory: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure()
    seed(("desk", OLD))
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
def test_legacy_store_reclaims_binding(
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
    assert (result.code, result.json()["participant"]["route"]) == (0, NEW)
    assert rows("SELECT route FROM participants WHERE handle = 'desk'") == [(NEW,)]


def test_failed_binding_with_null_session_is_valid(cb: Callboard, inventory: FakeBellhop) -> None:
    configure()
    seed(("desk", OLD))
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
    seed(("desk", OLD))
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
    seed(("desk", OLD))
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
    seed(("desk", OLD))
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
