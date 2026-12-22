import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from callboard.paths import store_path
from callboard.store import open_store
from helpers import Callboard, FakeBellhop, rows, seed

ROUTE = "2e20ffff-0000-4000-8000-000000000002"
OTHER = "2e20ffff-0000-4000-8000-000000000003"
AGY = "ec6cd418-25bd-4bc1-a160-3e884ed7664b"


def test_exact_claim_and_retry(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    first = cb("join", "worker", "--native-session", ROUTE, "--json")
    guard = rows("SELECT handle, revision, native_route FROM binding_guard")
    binding = rows("SELECT handle, kind, route, created_at, pruned_at FROM participants")
    retry = cb("join", "worker", "--native-session", ROUTE, "--json", clock="2026-11-21T09:00:00Z")
    assert rows("SELECT handle, revision, native_route FROM binding_guard") == guard
    assert rows("SELECT handle, kind, route, created_at, pruned_at FROM participants") == binding
    assert first.code == retry.code == 0
    assert first.json() == retry.json()
    assert first.json()["previous"] is None
    assert first.json()["displaced"] == []
    assert rows("SELECT last_active_at FROM participants") == [("2026-11-21T09:00:00Z",)]
    assert first.json()["participant"] == {
        "handle": "worker",
        "kind": "agent",
        "route": ROUTE,
        "created_at": "2026-11-14T09:00:00Z",
    }


def test_antigravity_session_claims_exactly(cb: Callboard, bellhop: FakeBellhop) -> None:
    contract = Path(__file__).parent / "contract"
    whoami = json.loads((contract / "whoami-no-agent.json").read_text())
    whoami["session"].update(session_id=AGY, harness="antigravity")
    bellhop.respond("whoami", whoami)
    result = cb("join", "worker", "--native-session", AGY, "--json")
    assert (result.code, result.json()["participant"]["route"]) == (0, AGY)


@pytest.mark.parametrize(
    "fixture,requested",
    [
        ("whoami.json", ROUTE),
        ("whoami-caller-unknown.json", ROUTE),
        ("whoami-no-agent.json", OTHER),
    ],
)
def test_identity_refusal(
    cb: Callboard, bellhop: FakeBellhop, fixture: str, requested: str
) -> None:
    bellhop.replay("whoami", fixture)
    result = cb("join", "worker", "--native-session", requested, "--json")
    assert result.code != 0
    assert result.json()["status"] == "error"
    assert not store_path(os.environ).exists()


@pytest.mark.parametrize(
    "handle,route,pruned",
    [
        ("worker", OTHER, False),
        ("worker", ROUTE, True),
        ("other", ROUTE, False),
        ("other", ROUTE, True),
        ("worker", None, False),
    ],
)
def test_conflicts_preserve_bindings(
    cb: Callboard, bellhop: FakeBellhop, handle: str, route: str | None, pruned: bool
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    seed((handle, route))
    with closing(open_store(store_path(os.environ))) as conn:
        if pruned:
            conn.execute(
                "UPDATE participants SET pruned_at = '2026-11-14' WHERE handle = ?", (handle,)
            )
    before = rows("SELECT handle, kind, route, pruned_at FROM participants")
    result = cb("join", "worker", "--native-session", ROUTE, "--json")
    assert result.code == 1
    assert result.json()["error"]["code"] == "handle_taken"
    assert rows("SELECT handle, kind, route, pruned_at FROM participants") == before


@pytest.mark.parametrize("same_handle", [True, False])
def test_competing_cli_processes(bellhop: FakeBellhop, same_handle: bool) -> None:
    with closing(open_store(store_path(os.environ))):
        pass

    def claim(pair: tuple[str, str]) -> subprocess.CompletedProcess[str]:
        handle, route = pair
        env = dict(os.environ)
        env["FAKE_BELLHOP_RAW"] = json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "session": {"session_id": route, "agent": None, "harness": "codex"},
            }
        )
        return subprocess.run(
            [
                str(Path(sys.executable).parent / "callboard"),
                "join",
                handle,
                "--native-session",
                route,
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    pairs = [("one", ROUTE), ("one" if same_handle else "two", OTHER if same_handle else ROUTE)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, pairs))
    assert sorted(result.returncode for result in results) == [0, 1], [
        (r.stdout, r.stderr) for r in results
    ]
    losing_pair, loser = next(
        (pair, result)
        for pair, result in zip(pairs, results, strict=True)
        if result.returncode != 0
    )
    failure = json.loads(loser.stdout)
    assert failure["error"]["code"] == "handle_taken"
    assert (failure["handle"], failure["requested_route"]) == losing_pair
    winning_pair, successful = next(
        (pair, result)
        for pair, result in zip(pairs, results, strict=True)
        if result.returncode == 0
    )
    winner = json.loads(successful.stdout)["participant"]
    assert (winner["handle"], winner["route"]) == winning_pair
    assert rows("SELECT handle, route FROM participants") == [(winner["handle"], winner["route"])]


@pytest.mark.parametrize(
    "session,warnings,exit_code",
    [
        ({"session_id": ROUTE, "harness": "codex"}, [], 0),
        ({"session_id": ROUTE, "harness": "codex", "agent": None}, ["incomplete"], 0),
        ({"session_id": ROUTE, "harness": "codex", "agent": None}, [], 1),
        ({"session_id": ROUTE, "harness": "codex", "agent": "named"}, [], 0),
    ],
)
def test_incomplete_or_unsuccessful_identity_fails_closed(
    cb: Callboard,
    bellhop: FakeBellhop,
    session: dict[str, object],
    warnings: list[str],
    exit_code: int,
) -> None:
    bellhop.respond(
        "whoami", {"schema_version": 1, "status": "ok", "warnings": warnings, "session": session}
    )
    bellhop.behave(exit_code=exit_code)
    result = cb("join", "worker", "--native-session", ROUTE, "--json")
    assert result.code != 0
    assert not store_path(os.environ).exists()


def test_ambiguous_route_cannot_be_idempotent(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    seed(("worker", ROUTE))
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, route, created_at) VALUES ('other', 'agent', ?, '2026-01-01')",
            (ROUTE,),
        )
    before = rows("SELECT handle, kind, route, pruned_at FROM participants ORDER BY handle")
    result = cb("join", "worker", "--native-session", ROUTE, "--json")
    assert result.json()["error"]["code"] == "handle_taken"
    assert rows("SELECT handle, kind, route, pruned_at FROM participants ORDER BY handle") == before


def test_retry_enrolls_preexisting_pair_and_preserves_reserved_handle(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    seed(("all", ROUTE))
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'all'") == [(None,)]
    result = cb("join", "all", "--native-session", ROUTE, "--json")
    assert result.code == 0
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'all'") == [(ROUTE,)]


def test_reserved_unclaimed_handle_is_rejected(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    result = cb("join", "all", "--native-session", ROUTE, "--json")
    assert result.json()["error"]["code"] == "usage"
    assert rows("SELECT handle FROM participants") == []


def test_claim_links_invitations_on_create_and_retry_but_not_conflict(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    seed(("sender", None))
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "INSERT INTO invitations (id, sender, session_id, body, created_at) VALUES ('first', 'sender', ?, 'hello', '2026-01-01')",
            (ROUTE,),
        )
    assert cb("join", "worker", "--native-session", ROUTE, "--json").code == 0
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "INSERT INTO invitations (id, sender, session_id, body, created_at) VALUES ('second', 'sender', ?, 'hello', '2026-01-01')",
            (ROUTE,),
        )
    assert cb("join", "other", "--native-session", ROUTE, "--json").code == 1
    assert rows("SELECT id, recipient FROM invitations ORDER BY id") == [
        ("first", "worker"),
        ("second", None),
    ]
    assert cb("join", "worker", "--native-session", ROUTE, "--json").code == 0
    assert rows("SELECT id, recipient FROM invitations ORDER BY id") == [
        ("first", "worker"),
        ("second", "worker"),
    ]


@pytest.mark.parametrize("options", [("--human",), ("--replace-route", "old")])
def test_claim_modes_are_mutually_exclusive(cb: Callboard, options: tuple[str, ...]) -> None:
    result = cb("join", "worker", "--native-session", ROUTE, *options, "--json")
    assert result.code == 2
    assert result.json()["error"]["code"] == "usage"


@pytest.mark.parametrize(
    "session_id,harness",
    [(ROUTE.upper(), "codex"), ("{" + ROUTE + "}", "codex"), (ROUTE, "unknown")],
)
def test_noncanonical_or_unsupported_native_identity_is_refused(
    cb: Callboard, bellhop: FakeBellhop, session_id: str, harness: str
) -> None:
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {"session_id": session_id, "harness": harness, "agent": None},
        },
    )
    result = cb("join", "worker", "--native-session", session_id, "--json")
    assert result.json()["error"]["code"] == "identity_not_found"
    assert not store_path(os.environ).exists()


def test_identity_override_does_not_prove_native_session(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    bellhop.replay("whoami", "whoami.json")
    monkeypatch.setenv("CALLBOARD_AS", "worker")
    result = cb("join", "worker", "--native-session", ROUTE, "--json")
    assert result.code != 0
    assert not store_path(os.environ).exists()
