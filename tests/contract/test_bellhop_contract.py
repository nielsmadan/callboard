import json
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from callboard.bellhop_client import (
    Reply,
    arrival,
    error_code,
    parse_configured_agent,
    parse_live_sessions,
    parse_message,
    parse_status,
    parse_verified_agent_inventory,
    parse_verified_session_inventory,
    parse_whoami,
    require_ok,
    warnings_of,
)
from callboard.errors import CallboardError
from callboard.models import ConfiguredAgent

CONTRACT = Path(__file__).resolve().parent
FIXTURES = sorted(path.name for path in CONTRACT.glob("*.json"))
UNUSED = {
    "bind.json",
    "bind-conflict.json",
    "doctor-failed.json",
    "inbox.json",
    "integration-export.json",
    "integration-show.json",
    "integration-show-claude.json",
    "launch-failed.json",
    "launch-live.json",
    "launch-started.json",
}
SEND_ERRORS = {
    "send-hls-unavailable.json": ("hls_unavailable", 5),
    "send-no-route.json": ("no_route", 4),
    "send-target-ambiguous.json": ("target_ambiguous", 3),
    "send-target-not-found.json": ("target_not_found", 3),
    "send-usage.json": ("usage", 2),
}


def _load(name: str) -> dict[str, object]:
    payload = json.loads((CONTRACT / name).read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    assert payload["schema_version"] == 1
    return payload


def test_every_fixture_is_parsed_or_named_unused() -> None:
    prefixes = ("whoami", "send-", "status", "settle", "sessions", "agents")
    assert [name for name in FIXTURES if not name.startswith(prefixes)] == sorted(UNUSED)


@pytest.mark.parametrize(
    "name",
    [name for name in FIXTURES if name.startswith("send-") and name not in SEND_ERRORS],
)
def test_every_stored_send_carries_a_message(name: str) -> None:
    payload = _load(name)
    message = parse_message(payload["message"])
    assert message is not None
    assert message.id == "bh_000000000001"
    if payload["status"] == "error":
        assert error_code(payload) in {
            "push_rejected",
            "interrupted",
            "internal_error",
            "launch_failed",
        }


@pytest.mark.parametrize(("name", "expected"), sorted(SEND_ERRORS.items()))
def test_every_refused_send_carries_its_code_and_no_message(
    name: str, expected: tuple[str, int]
) -> None:
    payload = _load(name)
    assert (error_code(payload), payload["exit_code"], "message" in payload) == (*expected, False)


def test_the_unconfirmed_send_passes_its_warning() -> None:
    assert warnings_of(_load("send-unconfirmed.json")) == [
        "cannot confirm: no transcript to read for this session"
    ]


def test_a_wake_is_pending_until_the_start_or_carries_why_it_waits_or_failed() -> None:
    woke = parse_message(_load("send-wake.json")["message"])
    waits = _load("send-wake-cannot-launch.json")
    failed = _load("send-wake-failed.json")
    stored = parse_message(failed["message"])
    assert woke is not None
    assert woke.state == "pending"
    assert (parse_message(waits["message"]), warnings_of(waits)) == (
        woke,
        ["cannot launch 'enki': its cwd /no/such/dir is not a directory; the message waits"],
    )
    assert stored is not None
    assert (error_code(failed), failed["exit_code"], stored.state) == ("launch_failed", 1, "failed")
    assert stored.detail is not None
    assert stored.detail.startswith("start failed: stopped at the trust-folder screen")


def test_whoami_results_parse_or_map_to_their_error() -> None:
    session = parse_whoami(require_ok(Reply(0, _load("whoami.json")), "whoami"))
    assert (session.agent, session.session_id) == ("enki", "2e2042a9-937c-4e03-ba25-74b5ba14a58f")
    unnamed = parse_whoami(require_ok(Reply(0, _load("whoami-no-agent.json")), "whoami"))
    assert (unnamed.agent, unnamed.session_id) == (None, "2e20ffff-0000-4000-8000-000000000002")
    with pytest.raises(CallboardError) as caught:
        require_ok(Reply(3, _load("whoami-caller-unknown.json")), "whoami")
    assert caught.value.code == "not_in_session"
    with pytest.raises(CallboardError) as ambiguous:
        require_ok(Reply(3, _load("whoami-caller-ambiguous.json")), "whoami")
    assert (ambiguous.value.code, str(ambiguous.value)) == (
        "identity_ambiguous",
        "bellhop whoami: the caller runs inside more than one live session",
    )


def test_status_results_parse() -> None:
    real = _load("status.json")
    assert {key: value.state for key, value in parse_status(real).items()} == {
        "bh_000000000002": "sent",
        "bh_000000000003": "pending",
    }
    assert warnings_of(real) == ["unknown message id bh_000000000001"]
    assert parse_status(_load("status-confirmed.json"))["bh_000000000001"].state == "confirmed"
    assert parse_status(_load("status-pending.json"))["bh_000000000001"].state == "pending"
    woken = parse_status(_load("status-woken.json"))["bh_000000000001"]
    assert (woken.state, woken.detail, arrival(woken)) == (
        "sent",
        "started with this prompt",
        "unproven",
    )


def test_settle_results_parse_and_never_show_that_a_text_arrived() -> None:
    real = require_ok(Reply(0, _load("settle.json")), "settle")
    found = parse_status(real)
    assert {key: (value.state, arrival(value)) for key, value in found.items()} == {
        "bh_000000000002": ("read", "settled"),
        "bh_000000000003": ("read", "settled"),
        "bh_000000000004": ("sent", "unproven"),
    }
    assert warnings_of(real) == ["unknown message id bh_000000000001"]


def test_a_confirmed_send_and_an_inbox_take_show_that_the_text_arrived() -> None:
    confirmed = parse_message(_load("send-confirmed.json")["message"])
    taken = parse_message(_load("send-read.json")["message"])
    assert confirmed is not None
    assert taken is not None
    assert (arrival(confirmed), arrival(taken)) == ("arrived", "arrived")


def test_sessions_and_agents_parse() -> None:
    sessions = _load("sessions.json")
    assert [(s.session_id, s.agent) for s in parse_verified_session_inventory(sessions)] == [
        ("2e2042a9-937c-4e03-ba25-74b5ba14a58f", "enki"),
        ("2e20ffff-0000-4000-8000-000000000002", None),
        ("7f00aa11-0000-4000-8000-000000000003", None),
        ("7f00bb22-0000-4000-8000-000000000004", None),
    ]
    assert [
        (s.session_id, s.agent, s.reachable, s.reachability_checked)
        for s in parse_live_sessions(sessions)
    ] == [
        ("2e2042a9-937c-4e03-ba25-74b5ba14a58f", "enki", True, True),
        ("2e20ffff-0000-4000-8000-000000000002", None, False, True),
        ("7f00aa11-0000-4000-8000-000000000003", None, True, True),
        ("7f00bb22-0000-4000-8000-000000000004", None, True, True),
    ]
    assert parse_verified_agent_inventory(_load("agents.json")).names == {
        "enki",
        "nanna",
        "scribe",
    }


def test_degraded_and_held_sends_are_told_apart_by_urgency() -> None:
    degraded = parse_message(_load("send-degraded.json")["message"])
    held = parse_message(_load("send-held.json")["message"])
    assert degraded is not None
    assert held is not None
    assert (degraded.urgency, degraded.state) == ("now", "sent")
    assert (held.urgency, held.state) == ("hold", "pending")


@pytest.mark.parametrize(
    "value",
    [None, [], {"id": "bh_1"}, {"id": 1, "state": "sent"}, {"id": "bh_1", "state": "lost"}],
)
def test_malformed_messages_are_rejected(value: object) -> None:
    assert parse_message(value) is None


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        (parse_status, {}),
        (parse_verified_session_inventory, {"warnings": [], "sessions": {}}),
        (parse_verified_agent_inventory, {"warnings": [], "agents": None}),
    ],
)
def test_missing_lists_are_a_bellhop_failure(
    parser: Callable[[Mapping[str, object]], object], payload: dict[str, object]
) -> None:
    with pytest.raises(CallboardError) as caught:
        parser(payload)
    assert caught.value.code == "bellhop_failed"


def test_parse_configured_agent_reads_contract_fixture() -> None:
    payload = _load("agents.json")
    assert parse_configured_agent(payload, "enki") == ConfiguredAgent(
        "enki", "2e2042a9-937c-4e03-ba25-74b5ba14a58f", ("scribe",)
    )
    assert parse_configured_agent(payload, "nanna") == ConfiguredAgent("nanna", None)
    assert parse_configured_agent(payload, "scribe") is None
    assert parse_configured_agent(payload, "ghost") is None
    assert parse_configured_agent(payload, "Nanna") is None
    assert parse_configured_agent(payload, "nann") is None


@pytest.mark.parametrize(
    ("binding", "expected_session"),
    [
        (None, None),
        ({"state": "starting", "session_id": None, "cause": "launch", "detail": None}, None),
        (
            {"state": "starting", "session_id": "sess-start", "cause": "launch", "detail": None},
            "sess-start",
        ),
        (
            {"state": "live", "session_id": "sess-live", "cause": "bind", "detail": None},
            "sess-live",
        ),
        (
            {"state": "failed", "session_id": None, "cause": "launch", "detail": "start failed"},
            None,
        ),
        (
            {
                "state": "failed",
                "session_id": "sess-failed",
                "cause": "launch",
                "detail": "start failed",
            },
            "sess-failed",
        ),
    ],
)
def test_parse_configured_agent_accepts_documented_bindings(
    binding: dict[str, object] | None, expected_session: str | None
) -> None:
    payload: dict[str, object] = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "agents": [{"agent": "nanna", "harness": "codex", "configured": True, "binding": binding}],
    }
    assert parse_configured_agent(payload, "nanna") == ConfiguredAgent("nanna", expected_session)


@pytest.mark.parametrize(
    "payload",
    [
        {"warnings": ["cannot start the drainer: denied"], "agents": []},
        {"warnings": ["incomplete"], "agents": []},
        {"agents": []},
        {"warnings": None, "agents": []},
        {"warnings": [], "agents": None},
        {
            "warnings": [],
            "agents": [
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
            ],
        },
        {
            "warnings": [],
            "agents": [
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
                {"agent": "enki", "harness": "claude", "configured": True, "binding": None},
                {"agent": "enki", "harness": "claude", "configured": True, "binding": None},
            ],
        },
        {
            "warnings": [],
            "agents": [
                {"agent": "nanna", "harness": "codex", "configured": True, "binding": None},
                {"agent": "orphan", "harness": "claude", "configured": False, "binding": None},
            ],
        },
        {
            "warnings": [],
            "agents": [
                {"agent": "nanna", "harness": "codex", "configured": "true", "binding": None}
            ],
        },
        {
            "warnings": [],
            "agents": [{"agent": "nanna", "harness": "codex", "configured": 1, "binding": None}],
        },
        {"warnings": [], "agents": [{"agent": "nanna", "harness": "codex", "configured": True}]},
        {
            "warnings": [],
            "agents": [{"agent": "nanna", "harness": "", "configured": True, "binding": None}],
        },
        {
            "warnings": [],
            "agents": [{"agent": "nanna", "harness": 7, "configured": True, "binding": None}],
        },
        {
            "warnings": [],
            "agents": [
                {
                    "agent": "nanna",
                    "harness": "codex",
                    "configured": True,
                    "binding": {"state": "starting"},
                }
            ],
        },
        {
            "warnings": [],
            "agents": [
                {
                    "agent": "nanna",
                    "harness": "codex",
                    "configured": True,
                    "binding": {"state": "live", "session_id": None},
                }
            ],
        },
        {
            "warnings": [],
            "agents": [
                {
                    "agent": "nanna",
                    "harness": "codex",
                    "configured": True,
                    "binding": {"state": "failed", "session_id": ""},
                }
            ],
        },
        {
            "warnings": [],
            "agents": [
                {
                    "agent": "nanna",
                    "harness": "codex",
                    "configured": True,
                    "binding": {"state": "unknown", "session_id": None},
                }
            ],
        },
    ],
)
def test_parse_configured_agent_rejects_unusable_evidence(payload: dict[str, object]) -> None:
    with pytest.raises(CallboardError) as caught:
        parse_configured_agent(payload, "nanna")
    assert caught.value.code == "bellhop_failed"
