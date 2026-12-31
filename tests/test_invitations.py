import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from callboard.paths import store_path
from callboard.ping import pending_rings
from callboard.store import MIGRATIONS, connect, migrate, open_store
from helpers import CLOCK, NEXT_WEEK, Callboard, FakeBellhop, Result, rows, seed

ALPHA = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
BETA = "2e20ffff-0000-4000-8000-000000000002"
BODY = "crew invite from @lead\nRun crew join lead."


@pytest.fixture
def directory(bellhop: FakeBellhop) -> FakeBellhop:
    bellhop.replay("sessions", "sessions.json")
    bellhop.replay("send", "send-confirmed.json")
    return bellhop


def _invite(cb: Callboard, *selection: str) -> Result:
    return cb("invite", "--as", "lead", *selection, "--json", stdin=BODY)


def test_invite_can_be_read_before_join_and_links_to_the_joining_handle(
    cb: Callboard, directory: FakeBellhop
) -> None:
    seed(("lead", None))
    result = _invite(cb, "--session", ALPHA)
    assert result.code == 0
    payload = result.json()
    identifier = payload["invitation"]["id"]
    assert payload["invitation"] == {
        "id": identifier,
        "sender": "lead",
        "session_id": ALPHA,
        "recipient": None,
        "body": BODY,
        "created_at": CLOCK,
    }
    [receipt] = payload["receipts"]
    assert receipt == {
        "recipient": None,
        "ping": "idle",
        "effective_ping": "idle",
        "ping_state": "confirmed",
        "bellhop_id": "bh_000000000001",
        "inline": False,
        "read_at": None,
    }
    [listing, sent] = directory.entries()
    assert listing["argv"] == ["sessions", "--json", f"--session={ALPHA}", "--no-probe"]
    assert sent["argv"] == [
        "send",
        "--session-only",
        "--urgency",
        "idle",
        "--from",
        "lead",
        "--key",
        f"{identifier}:{ALPHA}",
        "--confirm",
        "5",
        "--json",
        "--",
        ALPHA,
    ]
    assert sent["stdin"] == (
        f"callboard {identifier} invite from lead ({len(BODY)} chars);"
        f" read: callboard read {identifier}"
    )
    assert [
        row["handle"] for row in cb("who", "--as", "lead", "--json").json()["participants"]
    ] == ["lead"]

    directory.replay("whoami", "whoami.json")
    preview = cb("read", identifier, "--peek", "--json")
    assert preview.code == 0
    assert preview.json()["invitation"]["body"] == BODY
    assert cb("receipts", identifier, "--as", "lead", "--json").json()["receipts"][0] == receipt
    received = cb("read", identifier)
    assert received.code == 0
    assert received.out.splitlines()[1:] == [f"  {line}" for line in BODY.splitlines()]
    assert cb("join", "worker").code == 0
    linked = cb("receipts", identifier, "--as", "lead", "--json").json()
    assert linked["invitation"]["recipient"] == "worker"
    assert linked["receipts"] == [{**receipt, "recipient": "worker", "read_at": CLOCK}]


def test_inviting_an_already_joined_session_records_its_handle(
    cb: Callboard, directory: FakeBellhop
) -> None:
    seed(("lead", None), ("worker", "enki"))
    result = _invite(cb, "--title", "alpha", "--cwd", "/work/alpha")
    assert result.code == 0
    assert result.json()["receipts"][0]["recipient"] == "worker"


def test_invite_reports_ambiguity_with_candidates_without_sending(
    cb: Callboard, directory: FakeBellhop
) -> None:
    seed(("lead", None))
    fixture = Path(__file__).with_name("contract") / "sessions.json"
    sessions = json.loads(fixture.read_text(encoding="utf-8"))
    sessions["warnings"] = ["hooklinesinker reports: partial discovery"]
    directory.behave(raw=json.dumps(sessions))
    result = _invite(cb, "--title", "dup")
    assert result.code == 3
    payload = result.json()
    assert payload["error"]["code"] == "session_ambiguous"
    assert payload["candidates"] == [
        {"session_id": "7f00aa11-0000-4000-8000-000000000003", "title": "dup", "cwd": "/work/dup"},
        {"session_id": "7f00bb22-0000-4000-8000-000000000004", "title": "dup", "cwd": "/work/dup"},
    ]
    assert payload["warnings"] == ["hooklinesinker reports: partial discovery"]
    assert result.err == "callboard: hooklinesinker reports: partial discovery\n"
    assert directory.calls() == [["sessions", "--json", "--title=dup", "--no-probe"]]


@pytest.mark.parametrize(
    ("selection", "exit_code", "error"),
    [
        ((), 2, "usage"),
        (("--session", ALPHA[:8]), 3, "session_not_found"),
        (("--cwd", "/work/missing"), 3, "session_not_found"),
    ],
)
def test_invite_requires_an_exact_session_selection(
    cb: Callboard, directory: FakeBellhop, selection: tuple[str, ...], exit_code: int, error: str
) -> None:
    seed(("lead", None))
    result = _invite(cb, *selection)
    assert result.code == exit_code
    assert result.json()["error"]["code"] == error
    assert directory.calls() == (
        [["sessions", "--json", f"{selection[0]}={selection[1]}", "--no-probe"]]
        if selection
        else []
    )


def test_another_session_cannot_read_the_invitation(cb: Callboard, directory: FakeBellhop) -> None:
    seed(("lead", None))
    result = _invite(cb, "--title", "alpha")
    assert result.code == 0
    identifier = result.json()["invitation"]["id"]
    directory.replay("whoami", "whoami-no-agent.json")
    assert cb("join", "other").code == 0
    denied = cb("read", identifier, "--json")
    assert denied.code == 3
    assert denied.json()["error"]["code"] == "message_not_found"
    visible = cb("read", identifier, "--as", "lead", "--json")
    assert visible.code == 0
    assert visible.json()["invitation"]["recipient"] is None
    assert (
        cb("receipts", identifier, "--as", "lead", "--json").json()["receipts"][0]["read_at"]
        is None
    )
    directory.replay("whoami", "whoami.json")
    assert cb("join", "worker").code == 0
    directory.replay("whoami", "whoami-no-agent.json")
    assert cb("join", "worker", "--replace-route", "enki").code == 0
    for command in ("read", "receipts"):
        for identity in ((), ("--as", "worker")):
            denied = cb(command, identifier, "--json", *identity)
            assert denied.code == 3
            assert denied.json()["error"]["code"] == "message_not_found"
    directory.replay("whoami", "whoami.json")
    authorized = cb("read", identifier, "--json")
    assert authorized.code == 0
    assert authorized.json()["invitation"]["body"] == BODY


@pytest.mark.parametrize("via_env", [False, True])
def test_original_session_can_use_its_current_handle_after_renaming(
    cb: Callboard,
    directory: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    via_env: bool,
) -> None:
    seed(("lead", None), ("worker", "enki"))
    sent = _invite(cb, "--title", "alpha")
    identifier = sent.json()["invitation"]["id"]
    directory.replay("whoami", "whoami.json")
    assert cb("join", "renamed").code == 0
    if via_env:
        monkeypatch.setenv("CALLBOARD_AS", "renamed")
    identity = () if via_env else ("--as", "renamed")
    read = cb("read", identifier, "--json", *identity, clock=NEXT_WEEK)
    assert (read.code, read.json()["invitation"]["body"]) == (0, BODY)
    assert rows("SELECT last_active_at FROM participants WHERE handle = 'renamed'") == [
        (NEXT_WEEK,)
    ]
    delivery = cb("receipts", identifier, "--json", *identity, clock=NEXT_WEEK)
    (receipt,) = delivery.json()["receipts"]
    assert (delivery.code, receipt["recipient"], receipt["read_at"]) == (0, "worker", NEXT_WEEK)


@pytest.mark.parametrize("command", ["read", "receipts"])
def test_invitation_lookup_validates_identity_first(
    cb: Callboard, directory: FakeBellhop, command: str
) -> None:
    seed(("lead", None))
    sent = _invite(cb, "--title", "alpha")
    directory.replay("whoami", "whoami-caller-unknown.json")
    for identifier in (sent.json()["invitation"]["id"], "ci_999999999999"):
        unknown = cb(command, identifier, "--as", "ghost", "--json")
        assert (unknown.code, unknown.json()["error"]["code"]) == (3, "unknown_handle")
        empty = cb(command, identifier, "--as", "", "--json")
        assert (empty.code, empty.json()["error"]["code"]) == (2, "usage")
        outside = cb(command, identifier, "--json")
        assert (outside.code, outside.json()["error"]["code"]) == (3, "identity_not_found")


def test_invite_keeps_a_failed_receipt_when_bellhop_reports_a_different_target(
    cb: Callboard, directory: FakeBellhop
) -> None:
    seed(("lead", None))
    result = _invite(cb, "--session", BETA)
    assert result.code == 0
    payload = result.json()
    assert payload["warnings"] == [
        (
            f"ring failed for {BETA} ({payload['invitation']['id']}); invitation stored:"
            " bellhop resolved a different target"
        )
    ]
    assert payload["receipts"][0]["ping_state"] == "failed"
    assert payload["receipts"][0]["bellhop_id"] is None


def test_invitation_receipts_refresh_delivery_without_marking_the_body_read(
    cb: Callboard, directory: FakeBellhop
) -> None:
    seed(("lead", None))
    directory.replay("send", "send-sending.json")
    directory.replay("status", "status-confirmed.json")
    result = _invite(cb, "--title", "alpha")
    assert result.json()["receipts"][0]["ping_state"] == "sending"
    identifier = result.json()["invitation"]["id"]
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE invitations SET effective_ping = NULL WHERE id = ?", (identifier,))
    receipt = cb("receipts", identifier, "--as", "lead", "--json").json()["receipts"][0]
    assert (receipt["ping_state"], receipt["effective_ping"], receipt["read_at"]) == (
        "confirmed",
        "idle",
        None,
    )


def test_unchanged_held_receipt_uses_a_read_only_refresh(
    cb: Callboard, directory: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(("lead", None))
    directory.replay("send", "send-held.json")
    sent = _invite(cb, "--title", "alpha").json()
    identifier = sent["invitation"]["id"]
    [receipt] = sent["receipts"]
    assert (receipt["ping"], receipt["effective_ping"], receipt["ping_state"]) == (
        "idle",
        "hold",
        "pending",
    )
    fixture = Path(__file__).with_name("contract") / "send-held.json"
    status = json.loads(fixture.read_text(encoding="utf-8"))["message"]
    directory.behave(raw=json.dumps({"schema_version": 1, "status": "ok", "messages": [status]}))

    statements: list[str] = []

    def traced_store(path: Path) -> sqlite3.Connection:
        conn = open_store(path)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr("callboard.cli.invitations.open_store", traced_store)
    result = cb("receipts", identifier, "--as", "lead", "--json")
    assert (result.code, result.json()["receipts"]) == (0, [receipt])
    assert directory.calls()[-1] == ["status", receipt["bellhop_id"], "--json"]
    assert not any(sql == "BEGIN IMMEDIATE" for sql in statements)
    assert sum(sql.startswith("SELECT * FROM invitations") for sql in statements) == 1
    assert any(sql.startswith("SELECT recipient, ping_state, bellhop_id") for sql in statements)
    text = cb("receipts", identifier, "--as", "lead")
    assert text.out.splitlines()[1].split() == [ALPHA, "idle", "hold", "pending", "-"]


def test_old_invitation_receipts_use_stored_delivery(cb: Callboard, directory: FakeBellhop) -> None:
    seed(("lead", None))
    directory.replay("send", "send-sending.json")
    directory.replay("status", "status-confirmed.json")
    sent = _invite(cb, "--title", "alpha").json()
    identifier = sent["invitation"]["id"]
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "UPDATE invitations SET created_at = '2026-11-14T08:44:59Z' WHERE id = ?", (identifier,)
        )
    call_count = len(directory.calls())

    result = cb("receipts", identifier, "--as", "lead", "--json")

    assert (result.code, result.json()["receipts"]) == (0, sent["receipts"])
    assert len(directory.calls()) == call_count


def test_targeted_rings_query_only_the_requested_record_type(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("lead", None), ("worker", "enki"))
    bellhop.replay("sessions", "sessions.json")
    inviting = _invite(cb, "--title", "alpha").json()["invitation"]["id"]
    chatting = cb("dm", "worker", "hello", "--as", "lead", "--json").json()["message"]["id"]
    with closing(open_store(store_path(os.environ))) as conn:
        assert [ring.message_id for ring in pending_rings(conn, None)] == [chatting, inviting]
        for identifier, excluded in ((inviting, "receipts"), (chatting, "invitations")):

            def authorize(
                action: int, table: str | None, *_args: str | None, excluded_table: str = excluded
            ) -> int:
                if action == sqlite3.SQLITE_READ and table == excluded_table:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
            assert [ring.message_id for ring in pending_rings(conn, [identifier])] == [identifier]


def test_doctor_repings_an_unaccepted_invitation_with_the_same_key(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    seed(("lead", None))
    bellhop.replay("sessions", "sessions.json")
    result = _invite(cb, "--cwd", "/work/alpha")
    assert result.code == 0
    assert result.json()["receipts"][0]["ping_state"] == "pending"
    identifier = result.json()["invitation"]["id"]
    bellhop.replay("send", "send-held.json")
    held = _invite(cb, "--title", "alpha")
    assert held.code == 0
    assert held.json()["receipts"][0]["bellhop_id"] == "bh_000000000001"
    held_id = held.json()["invitation"]["id"]

    bellhop.replay("send", "send-confirmed.json")
    doctor = cb("doctor", "--reping", "--json")
    assert doctor.code == 0
    assert doctor.json()["repinged"] == 1
    sends = [call for call in bellhop.calls() if call[0] == "send"]
    assert sends == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "lead",
            "--key",
            key,
            "--confirm",
            "5",
            "--json",
            "--",
            ALPHA,
        ]
        for key in (f"{identifier}:{ALPHA}", f"{held_id}:{ALPHA}", f"{identifier}:{ALPHA}")
    ]
    receipt = cb("receipts", identifier, "--as", "lead", "--json").json()["receipts"][0]
    assert receipt["ping_state"] == "confirmed"


def _write_fake_bellhop(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "bellhop-custom"
    script.write_text(body, encoding="utf-8")
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "callboard" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f"ping_command = {json.dumps([sys.executable, str(script)])}\n", encoding="utf-8"
    )
    return script


def test_invite_does_not_fallback_on_old_bellhop_cli_and_repings_after_upgrade(
    cb: Callboard, tmp_path: Path
) -> None:
    seed(("lead", None))
    log = tmp_path / "calls.jsonl"
    mode = tmp_path / "mode"
    mode.write_text("old-json", encoding="utf-8")
    sessions_fixture = (Path(__file__).with_name("contract") / "sessions.json").read_text(
        encoding="utf-8"
    )
    confirmed_fixture = (Path(__file__).with_name("contract") / "send-confirmed.json").read_text(
        encoding="utf-8"
    )
    whoami_fixture = (Path(__file__).with_name("contract") / "whoami.json").read_text(
        encoding="utf-8"
    )
    _write_fake_bellhop(
        tmp_path,
        f"""
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(log)!r}).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\\n")
cmd = args[0] if args else ""
if cmd == "sessions":
    print({sessions_fixture!r})
    sys.exit(0)
if cmd == "whoami":
    print({whoami_fixture!r})
    sys.exit(0)
current = pathlib.Path({str(mode)!r}).read_text(encoding="utf-8").strip()
if cmd == "send" and "--session-only" in args and current == "old-json":
    print(json.dumps({{
        "schema_version": 1,
        "status": "error",
        "exit_code": 2,
        "error": {{"code": "usage", "message": "unrecognized arguments: --session-only"}},
    }}))
    sys.exit(2)
if cmd == "send" and "--session-only" in args and current == "old-plain":
    print("bellhop: error: unrecognized arguments: --session-only", file=sys.stderr)
    sys.exit(2)
if cmd == "send" and "--session-only" in args and current == "upgraded":
    print({confirmed_fixture!r})
    sys.exit(0)
print(json.dumps({{
    "schema_version": 1,
    "status": "error",
    "exit_code": 1,
    "error": {{"code": "internal_error", "message": f"unexpected call: {{args}}"}},
}}))
sys.exit(1)
""",
    )

    old_json = _invite(cb, "--session", ALPHA)
    assert old_json.code == 0
    payload = old_json.json()
    identifier = payload["invitation"]["id"]
    assert payload["receipts"] == [
        {
            "recipient": None,
            "ping": "idle",
            "effective_ping": None,
            "ping_state": "pending",
            "bellhop_id": None,
            "inline": False,
            "read_at": None,
        }
    ]
    assert payload["warnings"] == [
        (
            f"ring not sent for {ALPHA} ({identifier}); invitation stored:"
            " bellhop send: unrecognized arguments: --session-only;"
            " callboard and bellhop may not match;"
            " callboard doctor --reping rings it again once they do"
        )
    ]
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    sends = [call for call in calls if call[0] == "send"]
    assert sends == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "lead",
            "--key",
            f"{identifier}:{ALPHA}",
            "--confirm",
            "5",
            "--json",
            "--",
            ALPHA,
        ]
    ]

    preview = cb("read", identifier, "--peek", "--json")
    assert (preview.code, preview.json()["invitation"]["body"]) == (0, BODY)

    mode.write_text("old-plain", encoding="utf-8")
    still_old = cb("doctor", "--reping", "--json")
    assert still_old.code == 0
    assert still_old.json()["repinged"] == 0
    assert still_old.json()["warnings"] == [
        (
            f"ring outcome unclear for {ALPHA} ({identifier}); invitation stored:"
            " bellhop send printed no schema_version 1 JSON (exit 2):"
            " bellhop: error: unrecognized arguments: --session-only"
        )
    ]

    mode.write_text("upgraded", encoding="utf-8")
    reping = cb("doctor", "--reping", "--json")
    assert (reping.code, reping.json()["repinged"], reping.json()["warnings"]) == (0, 1, [])
    all_sends = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if json.loads(line)[0] == "send"
    ]
    assert all_sends == [sends[0], sends[0], sends[0]]
    receipt = cb("receipts", identifier, "--as", "lead", "--json").json()["receipts"][0]
    assert (receipt["ping_state"], receipt["effective_ping"], receipt["bellhop_id"]) == (
        "confirmed",
        "idle",
        "bh_000000000001",
    )


@pytest.mark.parametrize(
    ("fixture", "state", "warning_prefix", "repings"),
    [
        ("send-target-not-found.json", "failed", "ring failed", 0),
        ("send-no-route.json", "failed", "ring failed", 0),
        ("send-target-ambiguous.json", "failed", "ring failed", 0),
        ("send-hls-unavailable.json", "pending", "ring outcome unclear", 1),
    ],
)
def test_invite_does_not_fallback_on_stale_unavailable_or_transient_errors(
    cb: Callboard,
    directory: FakeBellhop,
    fixture: str,
    state: str,
    warning_prefix: str,
    repings: int,
) -> None:
    seed(("lead", None))
    directory.replay("send", fixture)
    result = _invite(cb, "--session", ALPHA)
    assert result.code == 0
    payload = result.json()
    identifier = payload["invitation"]["id"]
    [receipt] = payload["receipts"]
    assert (receipt["ping_state"], receipt["effective_ping"], receipt["bellhop_id"]) == (
        state,
        None,
        None,
    )
    assert len(payload["warnings"]) == 1
    assert payload["warnings"][0].startswith(
        f"{warning_prefix} for {ALPHA} ({identifier}); invitation stored: bellhop send:"
    )
    initial_sends = [call for call in directory.calls() if call[0] == "send"]
    assert initial_sends == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "lead",
            "--key",
            f"{identifier}:{ALPHA}",
            "--confirm",
            "5",
            "--json",
            "--",
            ALPHA,
        ]
    ]

    directory.replay("send", "send-confirmed.json")
    reping = cb("doctor", "--reping", "--json")
    assert (reping.code, reping.json()["repinged"], reping.json()["warnings"]) == (0, repings, [])
    all_sends = [call for call in directory.calls() if call[0] == "send"]
    assert all_sends == initial_sends * (1 + repings)
    after = cb("receipts", identifier, "--as", "lead", "--json").json()["receipts"][0]
    expected_after = ("confirmed", "idle", "bh_000000000001") if repings else ("failed", None, None)
    assert (after["ping_state"], after["effective_ping"], after["bellhop_id"]) == expected_after
    directory.replay("whoami", "whoami.json")
    assert cb("read", identifier, "--peek", "--json").json()["invitation"]["body"] == BODY


@pytest.mark.parametrize(
    "target",
    [
        {"kind": "agent", "agent": ALPHA, "session_id": ALPHA, "harness": "claude", "title": "a"},
        {"kind": "session", "agent": None, "session_id": BETA, "harness": "claude", "title": ALPHA},
        {
            "kind": "session",
            "agent": None,
            "session_id": f"{ALPHA}-suffix",
            "harness": "claude",
            "title": "prefix-match",
        },
        None,
    ],
)
def test_invite_rejects_mismatched_target_kinds_and_collisions_without_fallback(
    cb: Callboard, directory: FakeBellhop, target: dict[str, object] | None
) -> None:
    seed(("lead", None))
    directory.respond(
        "send",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "message": {
                "id": "bh_wrongtarget01",
                "state": "confirmed",
                "urgency": "idle",
                "target": target,
            },
        },
    )

    result = _invite(cb, "--session", ALPHA)
    assert result.code == 0
    payload = result.json()
    identifier = payload["invitation"]["id"]
    assert payload["warnings"] == [
        f"ring failed for {ALPHA} ({identifier}); invitation stored: bellhop resolved a different target"
    ]
    assert payload["receipts"][0]["ping_state"] == "failed"
    assert payload["receipts"][0]["bellhop_id"] is None
    assert payload["receipts"][0]["effective_ping"] is None
    reping = cb("doctor", "--reping", "--json")
    assert (reping.code, reping.json()["repinged"], reping.json()["warnings"]) == (0, 0, [])
    sends = [call for call in directory.calls() if call[0] == "send"]
    assert sends == [
        [
            "send",
            "--session-only",
            "--urgency",
            "idle",
            "--from",
            "lead",
            "--key",
            f"{identifier}:{ALPHA}",
            "--confirm",
            "5",
            "--json",
            "--",
            ALPHA,
        ]
    ]


def test_read_invitation_is_not_repinged_after_transient_ring_failure(
    cb: Callboard, directory: FakeBellhop
) -> None:
    seed(("lead", None))
    directory.replay("send", "send-hls-unavailable.json")
    sent = _invite(cb, "--session", ALPHA)
    assert sent.code == 0
    identifier = sent.json()["invitation"]["id"]
    assert sent.json()["receipts"][0]["ping_state"] == "pending"

    directory.replay("whoami", "whoami.json")
    assert cb("read", identifier).code == 0
    read_receipt = cb("receipts", identifier, "--as", "lead", "--json").json()["receipts"][0]
    assert (read_receipt["read_at"], read_receipt["ping_state"]) == (CLOCK, "pending")
    before = len(directory.calls())
    directory.replay("send", "send-confirmed.json")
    reping = cb("doctor", "--reping", "--json")
    assert (reping.code, reping.json()["repinged"], reping.json()["warnings"]) == (0, 0, [])
    assert [call for call in directory.calls()[before:] if call[0] == "send"] == []


@pytest.mark.parametrize("base_version", [3, 4])
def test_invites_migrate_an_existing_store_and_keep_its_participants(
    cb: Callboard, directory: FakeBellhop, base_version: int
) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(mode=0o700, parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:base_version])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('lead', 'human', ?)",
            (CLOCK,),
        )
    result = _invite(cb, "--title", "alpha")
    assert result.code == 0
    assert result.json()["invitation"]["sender"] == "lead"
