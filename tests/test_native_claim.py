import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from callboard.errors import CallboardError
from callboard.identity import session_handles
from callboard.models import ConfiguredAgent, LiveSession, Participant
from callboard.paths import config_path, store_path
from callboard.store import admit_dm_participant, open_store
from helpers import CLOCK, Callboard, FakeBellhop, rows, seed

ROUTE = "2e20ffff-0000-4000-8000-000000000002"
OTHER = "2e20ffff-0000-4000-8000-000000000003"
AGY = "ec6cd418-25bd-4bc1-a160-3e884ed7664b"
OPENCODE_A = "ses_d3f46b477ffeeADQSrdcZDDo7w"
OPENCODE_B = "ses_d3f46b46dffe3el0gT0Qja9v6z"


def _opencode_whoami(
    session_id: str = OPENCODE_A, *, agent: str | None = None
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "session": {"session_id": session_id, "harness": "opencode", "title": None, "agent": agent},
    }


def test_exact_claim_and_retry(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    first = cb("join", "worker", "--native-session", ROUTE, "--json")
    assert rows("SELECT handle, revision, native_route FROM binding_guard") == [
        ("worker", 2, ROUTE)
    ]
    binding = rows("SELECT handle, kind, route, created_at, pruned_at FROM participants")
    retry = cb("join", "worker", "--native-session", ROUTE, "--json", clock="2026-11-21T09:00:00Z")
    assert rows("SELECT handle, revision, native_route FROM binding_guard") == [
        ("worker", 3, ROUTE)
    ]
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


def _opencode_send_confirmed(session_id: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "message": {
            "id": "bh_000000000001",
            "key": None,
            "sender": "driver",
            "urgency": "idle",
            "state": "confirmed",
            "degraded_from": None,
            "route": "opencode-plugin",
            "detail": None,
            "created_at": "2026-11-14T09:00:00Z",
            "sent_at": "2026-11-14T09:00:00Z",
            "confirmed_at": "2026-11-14T09:00:00Z",
            "target": {
                "kind": "session",
                "agent": None,
                "session_id": session_id,
                "harness": "opencode",
                "title": None,
            },
        },
    }


def test_opencode_exact_claim_and_idempotent_retry(cb: Callboard, bellhop: FakeBellhop) -> None:
    bellhop.respond("whoami", _opencode_whoami(OPENCODE_A))
    first = cb("join", "worker", "--native-session", OPENCODE_A, "--json")
    guard = rows("SELECT handle, revision, native_route FROM binding_guard")
    binding = rows("SELECT handle, kind, route, created_at, pruned_at FROM participants")
    retry = cb(
        "join", "worker", "--native-session", OPENCODE_A, "--json", clock="2026-11-21T09:00:00Z"
    )
    assert first.code == retry.code == 0
    assert first.json() == retry.json()
    assert first.json()["previous"] is None
    assert first.json()["displaced"] == []
    assert first.json()["participant"] == {
        "handle": "worker",
        "kind": "agent",
        "route": OPENCODE_A,
        "created_at": "2026-11-14T09:00:00Z",
    }
    assert guard == [("worker", 2, OPENCODE_A)]
    assert rows("SELECT handle, revision, native_route FROM binding_guard") == [
        ("worker", 3, OPENCODE_A)
    ]
    assert rows("SELECT handle, kind, route, created_at, pruned_at FROM participants") == binding
    assert rows("SELECT last_active_at FROM participants") == [("2026-11-21T09:00:00Z",)]


@pytest.mark.parametrize("session_id", [OPENCODE_A, "sesabc123", "ses-root-1", "ses_"])
def test_opencode_documented_session_id_forms_claim_exactly(
    cb: Callboard, bellhop: FakeBellhop, session_id: str
) -> None:
    bellhop.respond("whoami", _opencode_whoami(session_id))
    result = cb("join", "worker", "--native-session", session_id, "--json")
    assert result.code == 0
    assert result.json()["participant"]["route"] == session_id
    assert rows("SELECT handle, revision, native_route FROM binding_guard") == [
        ("worker", 2, session_id)
    ]


@pytest.mark.parametrize(
    ("session_id", "harness"),
    [
        ("", "opencode"),
        ("ses", "opencode"),
        ("SES_abc123", "opencode"),
        ("xses_abc123", "opencode"),
        ("ses_bad/slash", "opencode"),
        ("ses_bad space", "opencode"),
        ("ses_bad:colon", "opencode"),
        ("ses_é", "opencode"),
        (ROUTE, "opencode"),
        (OPENCODE_A, "claude"),
        (OPENCODE_A, "codex"),
        (OPENCODE_A, "pi"),
        (OPENCODE_A, "antigravity"),
        (OPENCODE_A, "unknown"),
        ("sesabc123", "codex"),
    ],
)
def test_opencode_malformed_and_cross_harness_ids_are_refused(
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
    assert result.code == 3
    assert result.json()["error"]["code"] == "identity_not_found"
    assert not store_path(os.environ).exists()


@pytest.mark.parametrize(
    ("session", "warnings", "exit_code"),
    [
        ({"session_id": OPENCODE_A, "harness": "opencode"}, [], 0),
        ({"session_id": OPENCODE_A, "harness": "opencode", "agent": None}, ["incomplete"], 0),
        ({"session_id": OPENCODE_A, "harness": "opencode", "agent": None}, [], 1),
        ({"session_id": OPENCODE_A, "harness": "opencode", "agent": None}, [], 2),
        ({"session_id": OPENCODE_A, "harness": "opencode", "agent": "named"}, [], 0),
    ],
)
def test_opencode_incomplete_or_named_identity_fails_closed(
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
    result = cb("join", "worker", "--native-session", OPENCODE_A, "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "identity_not_found")
    assert not store_path(os.environ).exists()


def test_unverified_opencode_ordinary_join_fails_closed_before_store_write(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.respond("whoami", {**_opencode_whoami(OPENCODE_A), "warnings": ["partial discovery"]})
    result = cb("join", "worker", "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "identity_not_found")
    assert not store_path(os.environ).exists()


def test_opencode_same_pid_two_roots_conflicts_dm_and_reply(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("driver", None))

    bellhop.respond("whoami", _opencode_whoami(OPENCODE_A))
    claim_a = cb("join", "worker-a", "--native-session", OPENCODE_A, "--json")
    assert claim_a.code == 0
    assert claim_a.json()["participant"]["route"] == OPENCODE_A

    bellhop.respond("whoami", _opencode_whoami(OPENCODE_B))
    claim_b = cb("join", "worker-b", "--native-session", OPENCODE_B, "--json")
    assert claim_b.code == 0
    assert claim_b.json()["participant"]["route"] == OPENCODE_B

    before = rows("SELECT handle, kind, route, pruned_at FROM participants ORDER BY handle")

    bellhop.respond("whoami", _opencode_whoami(OPENCODE_B))
    mismatch_a = cb("join", "worker-a", "--native-session", OPENCODE_B, "--json")
    assert mismatch_a.code == 1
    assert mismatch_a.json()["error"]["code"] == "handle_taken"

    bellhop.respond("whoami", _opencode_whoami(OPENCODE_A))
    mismatch_b = cb("join", "worker-b", "--native-session", OPENCODE_A, "--json")
    assert mismatch_b.code == 1
    assert mismatch_b.json()["error"]["code"] == "handle_taken"

    wrong_requested = cb("join", "worker-c", "--native-session", OPENCODE_B, "--json")
    assert wrong_requested.code == 3
    assert wrong_requested.json()["error"]["code"] == "identity_not_found"

    assert rows("SELECT handle, kind, route, pruned_at FROM participants ORDER BY handle") == before

    bellhop.respond("send", _opencode_send_confirmed(OPENCODE_A))
    dm_to_a = cb("--as", "driver", "dm", "worker-a", "ping alpha", "--json")
    assert dm_to_a.code == 0
    msg_id = dm_to_a.json()["message"]["id"]
    send_calls = [call for call in bellhop.calls() if call[0] == "send"]
    assert send_calls == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "driver",
            "--key",
            f"{msg_id}:worker-a",
            "--confirm",
            "5",
            "--json",
            "--",
            OPENCODE_A,
        ]
    ]
    receipts = cb("--as", "driver", "receipts", msg_id, "--json")
    assert receipts.code == 0
    assert receipts.json()["receipts"][0]["recipient"] == "worker-a"
    assert receipts.json()["receipts"][0]["ping_state"] == "confirmed"
    assert receipts.json()["receipts"][0]["read_at"] is not None

    bellhop.respond("whoami", _opencode_whoami(OPENCODE_A))
    reply = cb("dm", "driver", "pong alpha", "--json")
    assert reply.code == 0
    assert reply.json()["message"]["sender"] == "worker-a"
    read_reply = cb("--as", "driver", "read", "@worker-a", "--json")
    assert read_reply.code == 0
    assert [msg["body"] for msg in read_reply.json()["messages"]] == ["pong alpha"]

    bellhop.respond("whoami", _opencode_whoami(OPENCODE_B))
    who_b = cb("who", "--json")
    assert who_b.code == 0
    assert who_b.json()["you"] == "worker-b"
    assert cb("inbox", "--json").json()["conversations"] == []


@pytest.mark.parametrize("same_handle", [True, False])
def test_opencode_competing_cli_processes(bellhop: FakeBellhop, same_handle: bool) -> None:
    with closing(open_store(store_path(os.environ))):
        pass

    def claim(pair: tuple[str, str]) -> subprocess.CompletedProcess[str]:
        handle, route = pair
        env = dict(os.environ)
        env["FAKE_BELLHOP_RAW"] = json.dumps(_opencode_whoami(route))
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

    pairs = [
        ("one", OPENCODE_A),
        ("one" if same_handle else "two", OPENCODE_B if same_handle else OPENCODE_A),
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, pairs))
    assert sorted(result.returncode for result in results) == [0, 1]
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


def test_opencode_claim_does_not_enroll_auto_reclaim(cb: Callboard, bellhop: FakeBellhop) -> None:
    cfg = config_path(os.environ)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('auto_reclaim_handles = ["worker"]\n', encoding="utf-8")
    bellhop.respond("whoami", _opencode_whoami(OPENCODE_A))
    assert cb("join", "worker", "--native-session", OPENCODE_A, "--json").code == 0
    diagnosis = cb("doctor", "--reclaim-handle", "worker", "--json").json()["reclaim"]
    assert (diagnosis["designated"], diagnosis["provenance"], diagnosis["eligibility"]) == (
        True,
        "unverified",
        "ineligible",
    )


def test_join_help_documents_native_session_id_metavar(
    cb: Callboard, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        cb("join", "--help")
    assert exited.value.code == 0
    assert "--native-session ID" in capsys.readouterr().out


def test_opencode_first_blocks_named_collision_downgrade_and_agrees_with_sessions(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    shared = "sesabc123"
    named_whoami = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "session": {"session_id": ROUTE, "harness": "codex", "title": None, "agent": shared},
    }
    bellhop.respond("whoami", _opencode_whoami(shared))
    assert cb("join", "worker-a", "--native-session", shared, "--json").code == 0
    assert rows("SELECT handle, native_route FROM binding_guard WHERE handle = 'worker-a'") == [
        ("worker-a", shared)
    ]

    assert cb("join", "worker-a", "--json").code == 0
    assert rows("SELECT handle, native_route FROM binding_guard WHERE handle = 'worker-a'") == [
        ("worker-a", shared)
    ]

    bellhop.respond("whoami", {**_opencode_whoami(shared), "warnings": ["partial discovery"]})
    downgrade = cb("join", "worker-a", "--json")
    assert (downgrade.code, downgrade.json()["error"]["code"]) == (3, "identity_not_found")
    assert rows("SELECT handle, native_route FROM binding_guard WHERE handle = 'worker-a'") == [
        ("worker-a", shared)
    ]

    bellhop.respond("whoami", named_whoami)
    assert cb("join", "worker-a", "--json").json()["error"]["code"] == "handle_taken"
    assert cb("join", "other", "--json").json()["error"]["code"] == "handle_taken"
    assert cb("who", "--json").json()["you"] is None
    assert rows("SELECT handle, route FROM participants ORDER BY handle") == [("worker-a", shared)]
    assert rows("SELECT handle, native_route FROM binding_guard WHERE handle = 'worker-a'") == [
        ("worker-a", shared)
    ]

    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                {
                    "session_id": shared,
                    "harness": "opencode",
                    "agent": None,
                    "title": None,
                    "cwd": "/work/a",
                    "reachable": True,
                },
                {
                    "session_id": ROUTE,
                    "harness": "codex",
                    "agent": shared,
                    "title": None,
                    "cwd": "/work/b",
                    "reachable": True,
                },
            ],
        },
    )
    listed = {
        row["session_id"]: row["handle"] for row in cb("sessions", "--json").json()["sessions"]
    }
    assert listed == {shared: "worker-a", ROUTE: None}

    bellhop.respond("whoami", _opencode_whoami(shared))
    moved = cb("join", "worker-moved", "--json")
    assert moved.code == 0
    assert moved.json()["displaced"] == ["worker-a"]
    assert rows("SELECT handle, route FROM participants ORDER BY handle") == [
        ("worker-a", None),
        ("worker-moved", shared),
    ]
    assert rows("SELECT handle, native_route FROM binding_guard ORDER BY handle") == [
        ("worker-a", None),
        ("worker-moved", shared),
    ]


@pytest.mark.parametrize("how", ["named_join", "first_dm_admission"])
def test_named_first_blocks_opencode_promotion_displacement_and_resolution(
    cb: Callboard, bellhop: FakeBellhop, how: str
) -> None:
    shared = "sesabc123"
    named_whoami = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "session": {"session_id": ROUTE, "harness": "codex", "title": None, "agent": shared},
    }
    seed(("driver", None))
    if how == "named_join":
        bellhop.respond("whoami", named_whoami)
        assert cb("join", shared, "--json").code == 0
    else:
        bellhop.respond(
            "agents",
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "agents": [
                    {
                        "agent": shared,
                        "configured": True,
                        "harness": "codex",
                        "binding": {"state": "live", "session_id": ROUTE},
                    }
                ],
            },
        )
        bellhop.replay("send", "send-pending.json")
        assert cb("--as", "driver", "dm", shared, "wake named", "--json").code == 0

    before = rows("SELECT handle, kind, route FROM participants ORDER BY handle")
    assert rows("SELECT handle, native_route FROM binding_guard WHERE handle = ?", shared) == [
        (shared, None)
    ]

    bellhop.respond("whoami", _opencode_whoami(shared))
    assert (
        cb("join", shared, "--native-session", shared, "--json").json()["error"]["code"]
        == "handle_taken"
    )
    assert cb("join", shared, "--json").json()["error"]["code"] == "handle_taken"
    assert cb("join", "worker-new", "--json").json()["error"]["code"] == "handle_taken"
    assert cb("who", "--json").json()["you"] is None
    assert cb("dm", "driver", "should not impersonate", "--json").json()["error"]["code"] == (
        "identity_not_found"
    )
    assert rows("SELECT handle, kind, route FROM participants ORDER BY handle") == before
    assert rows("SELECT handle, native_route FROM binding_guard WHERE handle = ?", shared) == [
        (shared, None)
    ]

    bellhop.respond("whoami", named_whoami)
    assert cb("who", "--json").json()["you"] == shared
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                {
                    "session_id": shared,
                    "harness": "opencode",
                    "agent": None,
                    "title": None,
                    "cwd": "/work/a",
                    "reachable": True,
                },
                {
                    "session_id": ROUTE,
                    "harness": "codex",
                    "agent": shared,
                    "title": None,
                    "cwd": "/work/b",
                    "reachable": True,
                },
            ],
        },
    )
    listed = {
        row["session_id"]: row["handle"] for row in cb("sessions", "--json").json()["sessions"]
    }
    assert listed == {shared: None, ROUTE: shared}


def test_admit_dm_participant_rejects_concurrent_exact_opencode_binding(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    shared = "sesabc123"
    bellhop.respond("whoami", _opencode_whoami(shared))
    assert cb("join", shared, "--native-session", shared, "--json").code == 0
    with (
        closing(open_store(store_path(os.environ))) as conn,
        pytest.raises(CallboardError) as caught,
    ):
        admit_dm_participant(conn, ConfiguredAgent(shared, ROUTE), CLOCK)
    assert caught.value.code == "handle_taken"


def test_opencode_replace_route_prune_and_session_handles_edge_cases(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    shared = "sesabc123"
    named_whoami = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "session": {"session_id": ROUTE, "harness": "codex", "title": None, "agent": shared},
    }
    bellhop.respond("whoami", _opencode_whoami(shared))
    assert cb("join", "worker-a", "--native-session", shared, "--json").code == 0

    bellhop.respond("whoami", named_whoami)
    transferred = cb("join", "worker-a", "--replace-route", shared, "--json")
    assert transferred.code == 0
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'worker-a'") == [(None,)]

    bellhop.respond("whoami", _opencode_whoami(shared))
    reclaimed_explicit = cb("join", "worker-a", "--replace-route", shared, "--json")
    assert reclaimed_explicit.code == 0
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'worker-a'") == [(shared,)]

    bellhop.respond(
        "sessions", {"schema_version": 1, "status": "ok", "warnings": [], "sessions": []}
    )
    bellhop.respond("agents", {"schema_version": 1, "status": "ok", "warnings": [], "agents": []})
    pruned = cb("prune", "--json", clock="2026-11-30T09:00:00Z")
    assert pruned.code == 0
    assert [p["handle"] for p in pruned.json()["participants"]] == ["worker-a"]
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'worker-a'") == [(None,)]
    assert (
        cb("join", "worker-a", "--native-session", shared, "--json").json()["error"]["code"]
        == "handle_taken"
    )

    sessions = [
        LiveSession(shared, None, "opencode", None, "/work", True, True),
        LiveSession(shared, "other-agent", "opencode", None, "/work", True, True),
    ]
    dup_members = [
        Participant("one", "agent", shared, CLOCK),
        Participant("two", "agent", shared, CLOCK),
    ]
    handles, warnings = session_handles(sessions, dup_members, exact_opencode={"one", "two"})
    assert handles == {}
    assert len(warnings) == 1 and "one, two" in warnings[0]
    non_exact_handles, non_exact_warnings = session_handles(
        [LiveSession(shared, "other-agent", "opencode", None, "/work", True, True)],
        [Participant("legacy", "agent", shared, CLOCK)],
    )
    assert (non_exact_handles, non_exact_warnings) == ({}, [])
