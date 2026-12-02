import json
import os
from contextlib import closing

import pytest

from callboard.paths import store_path
from callboard.store import MIGRATIONS, SCHEMA_V5, connect, migrate, open_store
from helpers import CLOCK, Callboard, FakeBellhop, rows, seed

ALPHA = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
BETA = "2e20ffff-0000-4000-8000-000000000002"
DUPLICATES = ["7f00aa11-0000-4000-8000-000000000003", "7f00bb22-0000-4000-8000-000000000004"]


@pytest.fixture
def directory(bellhop: FakeBellhop) -> FakeBellhop:
    bellhop.replay("sessions", "sessions.json")
    return bellhop


def test_sessions_reports_live_rows_and_their_handles(
    cb: Callboard, directory: FakeBellhop
) -> None:
    seed(("lead", "enki"), ("worker", BETA), ("stopped", "stopped"))
    result = cb("sessions", "--json")
    assert result.code == 0
    alpha, beta, first, second = result.json()["sessions"]
    assert alpha == {
        "session_id": ALPHA,
        "harness": "claude",
        "title": "alpha",
        "cwd": "/work/alpha",
        "handle": "lead",
        "reachable": True,
        "reachability_checked": True,
    }
    assert (beta["session_id"], beta["handle"], beta["reachable"]) == (BETA, "worker", False)
    assert [(row["session_id"], row["handle"]) for row in (first, second)] == [
        (identifier, None) for identifier in DUPLICATES
    ]
    assert directory.calls() == [["sessions", "--json"]]


def test_single_cwd_field_works_before_joining(cb: Callboard, directory: FakeBellhop) -> None:
    result = cb("sessions", "--title", "alpha", "--field", "cwd")
    assert (result.code, result.out, result.err) == (0, "/work/alpha\n", "")
    assert not store_path(os.environ).exists()
    assert directory.calls() == [["sessions", "--json", "--title=alpha", "--no-probe"]]


@pytest.mark.parametrize("legacy_screening", [False, True])
def test_sessions_reads_handles_from_a_store_before_participant_pruning(
    cb: Callboard, directory: FakeBellhop, legacy_screening: bool
) -> None:
    path = store_path(os.environ)
    path.parent.mkdir(parents=True)
    migrations = (*MIGRATIONS[:3], SCHEMA_V5) if legacy_screening else MIGRATIONS[:3]
    with closing(connect(path)) as conn:
        migrate(conn, migrations)
        conn.execute(
            "INSERT INTO participants (handle, kind, route, created_at)"
            " VALUES ('lead', 'agent', 'enki', ?)",
            (CLOCK,),
        )

    result = cb("sessions", "--title", "alpha", "--field", "handle")

    assert (result.code, result.out, result.err) == (0, "lead\n", "")
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [(str(len(migrations)),)]


@pytest.mark.parametrize("store_error", ["schema_too_new", "store_unavailable"])
def test_metadata_fields_work_when_the_roster_store_cannot_be_read(
    cb: Callboard, directory: FakeBellhop, store_error: str
) -> None:
    path = store_path(os.environ)
    if store_error == "schema_too_new":
        with closing(open_store(path)) as conn:
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                (str(len(MIGRATIONS) + 1),),
            )
    else:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"this is not a sqlite database")
    for field, value in (("cwd", "/work/alpha"), ("session_id", ALPHA)):
        found = cb("sessions", "--title", "alpha", "--field", field)
        assert (found.code, found.out, found.err) == (0, f"{value}\n", "")
    roster = cb("sessions", "--title", "alpha", "--json")
    assert (roster.code, roster.json()["error"]["code"]) == (1, store_error)


def test_session_filters_are_exact_and_combine(cb: Callboard, directory: FakeBellhop) -> None:
    picked = cb(
        "sessions", "--title", "dup", "--cwd", "/work/../work/dup", "--session", DUPLICATES[1]
    )
    assert picked.code == 0
    assert picked.out.splitlines()[-1].split() == [
        DUPLICATES[1],
        "pi",
        "dup",
        "/work/dup",
        "-",
        "yes",
    ]
    assert directory.calls() == [
        ["sessions", "--json", f"--session={DUPLICATES[1]}", "--title=dup", "--cwd=/work/dup"]
    ]
    empty = cb("sessions", "--title", "DUP", "--json")
    assert empty.code == 0
    assert empty.json()["sessions"] == []

    for title, cwd in (("alpha", "/work/dup"), ("dup", "/work/alpha")):
        empty = cb("sessions", "--session", DUPLICATES[1], "--title", title, "--cwd", cwd, "--json")
        assert empty.code == 0
        assert empty.json()["sessions"] == []


@pytest.mark.parametrize(
    ("title", "field", "diagnostic"),
    [
        ("dup", "cwd", "more than one live session matches; use --session ID"),
        ("missing", "cwd", "no live session matches"),
        ("alpha", "handle", "session has no handle"),
    ],
)
def test_single_field_requires_one_session_with_a_value(
    cb: Callboard, directory: FakeBellhop, title: str, field: str, diagnostic: str
) -> None:
    result = cb("sessions", "--title", title, "--field", field)
    assert result.code == 3
    assert result.err.startswith(f"callboard: {diagnostic}")
    if title == "dup":
        assert all(f"{identifier} pi dup /work/dup" in result.err for identifier in DUPLICATES)


def test_discovery_preserves_backend_warnings_and_escapes_titles_in_text(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.behave(
        raw=json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": ["probe stopped"],
                "sessions": [
                    {
                        "session_id": ALPHA,
                        "harness": "claude",
                        "title": "a\nb",
                        "reachable": False,
                        "reachability_checked": False,
                    }
                ],
            }
        )
    )
    result = cb("sessions")
    assert (result.code, result.err) == (0, "callboard: probe stopped\n")
    assert result.out.splitlines()[-1].split() == [ALPHA, "claude", r"a\nb", "-", "-", "unchecked"]


def test_older_bellhop_falls_back_to_full_discovery_with_scoped_warnings(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_BELLHOP_LEGACY_SESSIONS", "1")
    bellhop.behave(
        raw=json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": ["route checks stopped"],
                "sessions": [
                    {
                        "session_id": ALPHA,
                        "harness": "claude",
                        "title": "alpha",
                        "reachable": False,
                        "reason": None,
                    },
                    {"session_id": BETA, "harness": "codex", "title": "beta", "reachable": True},
                ],
            }
        )
    )
    result = cb("sessions", "--title", "alpha", "--json")
    assert result.code == 0
    payload = result.json()
    assert payload["warnings"] == ["unfiltered bellhop sessions: route checks stopped"]
    [session] = payload["sessions"]
    assert (session["session_id"], session["reachable"], session["reachability_checked"]) == (
        ALPHA,
        False,
        False,
    )
    assert bellhop.calls() == [["sessions", "--json", "--title=alpha"], ["sessions", "--json"]]

    missing = cb("sessions", "--title", "missing", "--field", "cwd")
    assert (missing.code, missing.out, missing.err) == (
        3,
        "",
        (
            "callboard: unfiltered bellhop sessions: route checks stopped\n"
            "callboard: no live session matches\n"
        ),
    )


def test_sessions_reports_hooklinesinker_unavailability(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    bellhop.replay("sessions", "send-hls-unavailable.json")
    result = cb("sessions", "--json")
    assert result.code == 5
    assert result.json()["error"]["code"] == "hls_unavailable"
