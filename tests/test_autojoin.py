import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard import autojoin as aj
from callboard.cli import read_stdin
from callboard.config import AutojoinConfig, AutojoinSkipRule, Config
from callboard.errors import CallboardError
from callboard.groups import start_group as real_start_group
from callboard.identity import join_agent as real_join_agent
from callboard.models import BellhopSession, Runtime
from callboard.paths import config_path, store_path
from callboard.store import (
    PruneCandidate,
    Session,
    join_participant,
    open_store,
    prune_participants,
)
from helpers import CLOCK, FAKES, Callboard, FakeBellhop, rows, seed

NAMED_SESSION = "2e2042a9-937c-4e03-ba25-74b5ba14a58f"
UNNAMED_SESSION = "2e20ffff-0000-4000-8000-000000000002"
OLD_NATIVE = "11111111-1111-4111-8111-111111111111"
AGY_SESSION = "ec6cd418-25bd-4bc1-a160-3e884ed7664b"


def _write_config(text: str) -> Path:
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _init_repo(path: Path, origin: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    if origin is not None:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return path


def _make_fake_clock(start: float = 100.0) -> tuple[Any, Any, list[float]]:
    current = [start]
    sleeps: list[float] = []

    def now() -> float:
        return current[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        current[0] += seconds

    return now, sleep, sleeps


def _subprocess_env(
    tmp_path: Path, *, extra_path: Path | None = None, extra_env: dict[str, str] | None = None
) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["XDG_DATA_HOME"] = str(tmp_path / "data-home")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "config-home")
    env["XDG_STATE_HOME"] = str(tmp_path / "state-home")
    for key in [key for key in env if key.startswith(("CALLBOARD_", "FAKE_BELLHOP_"))]:
        del env[key]
    env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
    path_parts = [
        *([str(extra_path)] if extra_path is not None else []),
        str(FAKES),
        str(Path(sys.executable).parent),
        os.defpath,
    ]
    env["PATH"] = os.pathsep.join(path_parts)
    if extra_env:
        env.update(extra_env)
    return env


def test_repo_name_and_default_handle_derivation() -> None:
    home = Path("/Users/example")
    checkout = home / "work/flow/backend2"
    assert aj.repo_name("git@github.com:org/flow-backend.git", checkout) == "flow-backend"
    assert aj.repo_name("https://github.com/org/Widget.Kit/", checkout) == "widget-kit"
    assert aj.repo_name("https://github.com/org/.git", checkout) == "backend"
    assert aj.repo_name(None, home / "work/proj/pack1") == "pack"
    assert aj.repo_name(None, home / "work/proj/123") == "123"
    assert aj.default_handle("pack", home / "work/proj/pack1") == "pack1"
    assert aj.default_handle("callboard", home / "work/callboard/dev2") == "callboard2"
    assert aj.default_handle("callboard", home / "work/all/callboard") == "callboard"
    long_handle = aj.default_handle("a" * 70, home / "work/dev42")
    assert len(long_handle) == 64
    assert long_handle.endswith("42")


def test_suffixed_handles_skips_taken_and_broadcasts_within_limit() -> None:
    assert next(aj.suffixed_handles("app1", {"app1", "app1-2"})) == "app1-3"
    long_candidate = next(aj.suffixed_handles("a" * 64, set()))
    assert len(long_candidate) == 64
    assert long_candidate.endswith("-2")


def test_exclude_group_paths_uses_home_expansion_and_path_components(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = {"HOME": str(home)}
    cfg = AutojoinConfig(exclude_group_paths=("~/scratch", "/opt/external"))
    assert aj.group_excluded(home / "scratch", cfg, env)
    assert aj.group_excluded(home / "scratch/nested/repo", cfg, env)
    assert not aj.group_excluded(home / "scratch2/repo", cfg, env)
    assert not aj.group_excluded(home / "scratch/..", cfg, env)
    assert not aj.group_excluded(home / "scratch/../work/repo", cfg, env)
    assert not aj.group_excluded(home / "work/repo", cfg, env)
    assert aj.group_excluded(Path("/opt/external/lib"), cfg, env)
    assert not aj.group_excluded(Path("/opt/external-copy/lib"), cfg, env)
    assert not aj.group_excluded(Path("/opt/external/../other"), cfg, env)


def test_hook_input_cwd_env_and_output_formats() -> None:
    assert aj.parse_hook_input("") == {}
    assert aj.parse_hook_input("not json") == {}
    assert aj.parse_hook_input("[1, 2]") == {}
    assert aj.parse_hook_input('{"cwd": "/w/app"}') == {"cwd": "/w/app"}

    assert aj.resolve_cwd("/override", {"cwd": "/stdin"}, "/proc") == Path("/override")
    assert aj.resolve_cwd(None, {"cwd": "/stdin"}, "/proc") == Path("/stdin")
    assert aj.resolve_cwd(None, {}, "/proc") == Path("/proc")
    assert aj.resolve_cwd(".", {}, "/proc/worker-abc") == Path("/proc/worker-abc")
    assert aj.resolve_cwd("../sibling", {}, "/proc/child") == Path("/proc/sibling")
    assert aj.resolve_cwd("~/sub", {}, "/proc", env={"HOME": "/custom/home"}) == Path(
        "/custom/home/sub"
    )

    ag_env = aj.hook_env("antigravity", {"conversationId": "c-1"}, {"OTHER": "1"})
    assert ag_env["ANTIGRAVITY_CONVERSATION_ID"] == "c-1"
    kept = aj.hook_env(
        "antigravity",
        {"conversationId": "c-1"},
        {"ANTIGRAVITY_CONVERSATION_ID": "c-0"},
    )
    assert kept["ANTIGRAVITY_CONVERSATION_ID"] == "c-0"
    empty_replaced = aj.hook_env(
        "antigravity",
        {"conversationId": "c-1"},
        {"ANTIGRAVITY_CONVERSATION_ID": ""},
    )
    assert empty_replaced["ANTIGRAVITY_CONVERSATION_ID"] == "c-1"
    assert "ANTIGRAVITY_CONVERSATION_ID" not in aj.hook_env("claude", {"conversationId": "c-1"}, {})

    for harness in ("claude", "codex"):
        out = json.loads(aj.format_hook_output("joined", harness))
        assert out == {
            "systemMessage": "Callboard: joined",
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "Callboard: joined",
            },
        }
    assert json.loads(aj.format_hook_output("joined", "cursor")) == {
        "additional_context": "Callboard: joined"
    }
    assert json.loads(aj.format_hook_output("joined", "antigravity")) == {
        "injectSteps": [{"systemMessage": {"systemMessage": "Callboard: joined"}}]
    }
    assert aj.format_hook_output("joined", "plain") == "Callboard: joined"


def test_skip_rules_preserve_order_and_scope_by_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bellhop: FakeBellhop, cb: Callboard
) -> None:
    _write_config(
        "[autojoin]\n"
        "wait_seconds = 0\n\n"
        "[[autojoin.skip]]\n"
        'harnesses = ["codex"]\n'
        'env = "DISPATCH_MANUAL"\n'
        'env_value = "1"\n'
        'note = "Codex manual join note."\n\n'
        "[[autojoin.skip]]\n"
        'cwd_name_regex = "worker-[0-9a-f]{32}"\n'
        'note = "External launcher assigns this handle."\n'
    )
    worker_dir = tmp_path / ("worker-" + "a" * 32)
    worker_dir.mkdir()
    monkeypatch.setenv("DISPATCH_MANUAL", "1")

    codex = cb("autojoin", "--harness", "codex", stdin=json.dumps({"cwd": str(worker_dir)}))
    assert codex.code == 0
    assert json.loads(codex.out)["systemMessage"] == "Callboard: Codex manual join note."
    assert bellhop.calls() == []
    assert not store_path(os.environ).exists()

    plain = cb("autojoin", "--harness", "plain", stdin=json.dumps({"cwd": str(worker_dir)}))
    assert plain.code == 0
    assert plain.out.strip() == "Callboard: External launcher assigns this handle."
    assert bellhop.calls() == []

    repo = _init_repo(tmp_path / "regular-repo", "https://example.org/app.git")
    bellhop.replay("whoami", "whoami-no-agent.json")
    claude = cb("autojoin", "--harness", "claude", stdin=json.dumps({"cwd": str(repo)}))
    assert claude.code == 0
    claude_payload = json.loads(claude.out)
    assert "joined callboard as `app`" in claude_payload["systemMessage"]
    assert (
        claude_payload["hookSpecificOutput"]["additionalContext"] == claude_payload["systemMessage"]
    )


def test_similar_basenames_do_not_match_exact_regex(
    tmp_path: Path, bellhop: FakeBellhop, cb: Callboard
) -> None:
    _write_config(
        "[autojoin]\n"
        "wait_seconds = 0\n\n"
        "[[autojoin.skip]]\n"
        'cwd_name_regex = "worker-[0-9a-f]{32}"\n'
        'note = "Skipped."\n'
    )
    bellhop.replay("whoami", "whoami-no-agent.json")
    for name, expected in (
        ("worker-123", "app123"),
        ("worker-" + "a" * 31 + "g", "app"),
        ("worker-" + "a" * 32 + "-copy", "app"),
    ):
        repo = _init_repo(tmp_path / name, "https://example.org/app.git")
        store_path(os.environ).unlink(missing_ok=True)
        result = cb("autojoin", "--cwd", str(repo), "--json")
        assert result.code == 0
        payload = result.json()
        assert payload["outcome"] == "joined"
        assert payload["handle"] == expected
        assert payload["group"] == {
            "name": "app",
            "conversation": "group:app",
            "status": "created",
        }


def test_disabled_autojoin_and_cwd_paths_skip_before_any_calls(
    tmp_path: Path, bellhop: FakeBellhop, cb: Callboard
) -> None:
    _write_config("[autojoin]\nenabled = false\n")
    result = cb("autojoin", "--json")
    assert result.code == 0
    assert result.json()["outcome"] == "skipped"
    assert result.json()["reason"] == "disabled"
    assert bellhop.calls() == []
    assert not store_path(os.environ).exists()

    _write_config(
        '[autojoin]\n[[autojoin.skip]]\ncwd_paths = ["~/managed"]\nnote = "Managed directory."\n'
    )
    managed = tmp_path / "home/managed/task1"
    managed.mkdir(parents=True)
    skipped = cb("autojoin", "--cwd", str(managed), "--json")
    assert skipped.code == 0
    assert skipped.json()["outcome"] == "skipped"
    assert skipped.json()["note"] == "Managed directory."
    assert bellhop.calls() == []


def test_bounded_session_discovery_retries_and_fast_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bellhop: FakeBellhop
) -> None:
    now, sleep, sleeps = _make_fake_clock()
    calls = 0

    def flaky_whoami(_caller: Any, *, strict_deadline: bool = False) -> tuple[BellhopSession, str]:
        nonlocal calls
        calls += 1
        assert strict_deadline
        if calls < 3:
            raise CallboardError("not live yet", code="not_in_session")
        return BellhopSession(UNNAMED_SESSION, None), "codex"

    monkeypatch.setattr(aj, "join_whoami", flaky_whoami)
    repo = _init_repo(tmp_path / "app")
    rt = Runtime(os.environ, lambda: CLOCK, lambda: "000000000001", lambda: "")
    result = aj.run_autojoin(
        rt,
        Config(),
        aj.AutojoinOptions(cwd=str(repo)),
        aj.AutojoinDeps(now=now, sleep=sleep),
    )
    assert result.outcome == "joined"
    assert result.handle == "app"
    assert calls == 3
    assert sleeps == [0.5, 0.5]

    now2, sleep2, sleeps2 = _make_fake_clock()
    monkeypatch.setattr(
        aj,
        "join_whoami",
        lambda _caller, *, strict_deadline=False: (_ for _ in ()).throw(
            CallboardError("not live", code="not_in_session")
        ),
    )
    timed_out = aj.run_autojoin(
        rt,
        Config(autojoin=AutojoinConfig(wait_seconds=1.0, poll_interval=0.5)),
        aj.AutojoinOptions(cwd=str(repo)),
        aj.AutojoinDeps(now=now2, sleep=sleep2),
    )
    assert timed_out.outcome == "not_in_session"
    assert sleeps2 == [0.5, 0.5]

    now3, sleep3, sleeps3 = _make_fake_clock()
    monkeypatch.setattr(
        aj,
        "join_whoami",
        lambda _caller, *, strict_deadline=False: (_ for _ in ()).throw(
            CallboardError("ambiguous", code="identity_ambiguous")
        ),
    )
    ambiguous = aj.run_autojoin(
        rt,
        Config(autojoin=AutojoinConfig(wait_seconds=6.0, poll_interval=0.5)),
        aj.AutojoinOptions(cwd=str(repo)),
        aj.AutojoinDeps(now=now3, sleep=sleep3),
    )
    assert ambiguous.outcome == "failed"
    assert ambiguous.reason == "identity_ambiguous"
    assert sleeps3 == []


def test_already_joined_session_returns_from_away_and_handles_no_back_and_errors(
    tmp_path: Path, bellhop: FakeBellhop, cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert cb("join", "enki").code == 0

    plain = cb("autojoin", "--wait", "0", "--json")
    assert plain.code == 0
    assert plain.json()["outcome"] == "already_joined"
    assert plain.json()["handle"] == "enki"
    assert plain.json()["existing"] is True
    assert plain.json()["away_ended"] is False

    assert cb("away", "restarting").code == 0
    kept = cb("autojoin", "--wait", "0", "--no-back", "--json")
    assert kept.code == 0
    assert kept.json()["away_ended"] is False
    assert rows("SELECT count(*) FROM away") == [(1,)]

    returned = cb("autojoin", "--wait", "0", "--json")
    assert returned.code == 0
    data = returned.json()
    assert data["outcome"] == "already_joined"
    assert data["handle"] == "enki"
    assert data["away_ended"] is True
    assert "ran `callboard back`" in data["note"]
    assert rows("SELECT count(*) FROM away") == [(0,)]

    assert cb("away", "maintenance").code == 0
    monkeypatch.setattr(
        aj,
        "end_away",
        lambda *_args: (_ for _ in ()).throw(
            CallboardError("store locked", code="store_unavailable")
        ),
    )
    failed_back = cb("autojoin", "--wait", "0", "--json")
    assert failed_back.code == 0
    fb_data = failed_back.json()
    assert fb_data["outcome"] == "already_joined"
    assert fb_data["handle"] == "enki"
    assert fb_data["route"] == "enki"
    assert fb_data["away_ended"] is False
    assert "run `callboard back` yourself" in fb_data["note"]
    assert fb_data["warnings"]


def test_named_agent_outside_and_inside_checkout_and_conflict(
    tmp_path: Path, bellhop: FakeBellhop, cb: Callboard
) -> None:
    bellhop.replay("whoami", "whoami.json")
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    outside = cb("autojoin", "--cwd", str(plain_dir), "--wait", "0", "--json")
    assert outside.code == 0
    assert outside.json()["outcome"] == "joined"
    assert outside.json()["handle"] == "enki"
    assert outside.json()["group"] is None

    store_path(os.environ).unlink()
    repo = _init_repo(tmp_path / "app", "https://example.org/app.git")
    inside = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert inside.code == 0
    assert inside.json()["outcome"] == "joined"
    assert inside.json()["handle"] == "enki"
    assert inside.json()["group"] == {
        "name": "app",
        "conversation": "group:app",
        "status": "created",
    }

    store_path(os.environ).unlink()
    seed(("enki", None))
    human_conflict = cb("autojoin", "--cwd", str(plain_dir), "--wait", "0", "--json")
    assert human_conflict.code == 0
    assert human_conflict.json()["outcome"] == "conflict"
    assert human_conflict.json()["reason"] == "handle_taken"
    assert "Do not join under another handle" in human_conflict.json()["note"]
    assert rows("SELECT handle FROM participants") == [("enki",)]

    store_path(os.environ).unlink()
    seed(("enki", "other-session"))
    agent_conflict = cb("autojoin", "--cwd", str(plain_dir), "--wait", "0", "--json")
    assert agent_conflict.code == 0
    assert agent_conflict.json()["outcome"] == "conflict"
    assert "Callboard said:" in agent_conflict.json()["note"]
    assert rows("SELECT handle, route FROM participants") == [("enki", "other-session")]


def test_unnamed_session_collisions_reclaim_pruned_and_broadcast_word(
    tmp_path: Path, bellhop_routes: FakeBellhop, cb: Callboard
) -> None:
    bellhop_routes.replay("whoami", "whoami-no-agent.json")
    not_repo = tmp_path / "plain"
    not_repo.mkdir()
    skipped = cb("autojoin", "--cwd", str(not_repo), "--wait", "0", "--json")
    assert skipped.code == 0
    assert skipped.json()["outcome"] == "skipped"
    assert skipped.json()["reason"] == "not_a_git_checkout"
    assert not store_path(os.environ).exists()

    repo = _init_repo(tmp_path / "app")
    seed(("app", None))
    human_skip = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert human_skip.json()["outcome"] == "joined"
    assert human_skip.json()["handle"] == "app-2"

    store_path(os.environ).unlink()
    seed(("app", "other-live-1"), ("app-2", "other-live-2"))
    suffixed = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert suffixed.json()["outcome"] == "joined"
    assert suffixed.json()["handle"] == "app-3"

    store_path(os.environ).unlink()
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "app", "agent", OLD_NATIVE, CLOCK, Session(native_route=OLD_NATIVE))
    _write_config('auto_reclaim_handles = ["app"]\n[autojoin]\nwait_seconds = 0\n')
    reclaimed = cb("autojoin", "--cwd", str(repo), "--json")
    assert reclaimed.json()["outcome"] == "joined"
    assert reclaimed.json()["handle"] == "app"
    assert reclaimed.json()["route"] == UNNAMED_SESSION

    store_path(os.environ).unlink()
    _write_config("[autojoin]\nwait_seconds = 0\n")
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "app", "agent", "old-pruned-route", CLOCK)
        prune_participants(conn, [PruneCandidate("app", "old-pruned-route", CLOCK)], CLOCK)
    pruned_skip = cb("autojoin", "--cwd", str(repo), "--json")
    assert pruned_skip.json()["outcome"] == "joined"
    assert pruned_skip.json()["handle"] == "app-2"

    store_path(os.environ).unlink()
    broadcast_repo = _init_repo(tmp_path / "all")
    broadcast_res = cb("autojoin", "--cwd", str(broadcast_repo), "--json")
    assert broadcast_res.json()["outcome"] == "joined"
    assert broadcast_res.json()["handle"] == "all-2"


def test_project_group_closed_excluded_race_and_timeout_after_join(
    tmp_path: Path, bellhop: FakeBellhop, cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    repo = _init_repo(tmp_path / "app")
    seed(("owner", None))
    assert cb("--as", "owner", "group", "create", "app", "--members", "owner").code == 0

    closed = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert closed.json()["outcome"] == "joined"
    assert closed.json()["handle"] == "app"
    assert closed.json()["group"] == {
        "name": "app",
        "conversation": "group:app",
        "status": "closed",
    }

    store_path(os.environ).unlink()
    scratch_repo = _init_repo(tmp_path / "home/scratch/demo")
    _write_config('[autojoin]\nwait_seconds = 0\nexclude_group_paths = ["~/scratch"]\n')
    excluded = cb("autojoin", "--cwd", str(scratch_repo), "--json")
    assert excluded.json()["outcome"] == "joined"
    assert excluded.json()["group"] is None
    assert "has no project group here" in excluded.json()["note"]

    store_path(os.environ).unlink()
    _write_config("[autojoin]\nwait_seconds = 0\n")
    no_group = cb("autojoin", "--cwd", str(repo), "--no-group", "--json")
    assert no_group.json()["outcome"] == "joined"
    assert no_group.json()["group"] is None

    store_path(os.environ).unlink()

    def race_start(*args: Any, **kwargs: Any) -> Any:
        real_start_group(*args, **kwargs)
        raise CallboardError("group exists", code="group_exists")

    monkeypatch.setattr(aj, "start_group", race_start)
    raced = cb("autojoin", "--cwd", str(repo), "--json")
    assert raced.json()["outcome"] == "joined"
    assert raced.json()["group"] == {
        "name": "app",
        "conversation": "group:app",
        "status": "joined",
    }

    store_path(os.environ).unlink()
    base_time = time.monotonic()
    clock = [base_time]

    def join_then_expire(*args: Any, **kwargs: Any) -> Any:
        outcome = real_join_agent(*args, **kwargs)
        clock[0] = base_time + 5.0
        return outcome

    monkeypatch.setattr(aj, "join_agent", join_then_expire)
    rt = Runtime(os.environ, lambda: CLOCK, lambda: "000000000001", lambda: "")
    timed_group = aj.run_autojoin(
        rt,
        Config(autojoin=AutojoinConfig(timeout=1.0, wait_seconds=0.0)),
        aj.AutojoinOptions(cwd=str(repo)),
        aj.AutojoinDeps(now=lambda: clock[0]),
    )
    assert timed_group.outcome == "joined"
    assert timed_group.handle == "app"
    assert timed_group.group == aj.AutojoinGroup("app", "group:app", "failed")
    assert timed_group.warnings


def test_as_rejected_callboard_as_ignored_and_malformed_config_handling(
    tmp_path: Path, bellhop: FakeBellhop, cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejected = cb("autojoin", "--as", "enki")
    assert rejected.code == 2
    assert "does not take --as" in rejected.err

    rejected_before = cb("--as", "enki", "autojoin")
    assert rejected_before.code == 2

    for empty in (("autojoin", "--as", ""), ("--as", "", "autojoin")):
        refused = cb(*empty)
        assert refused.code == 2
        assert "does not take --as" in refused.err

    repo = _init_repo(tmp_path / "app")
    seed(("human-user", None))
    monkeypatch.setenv("CALLBOARD_AS", "human-user")
    bellhop.replay("whoami", "whoami-no-agent.json")
    ignored_env = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert ignored_env.code == 0
    assert ignored_env.json()["handle"] == "app"

    _write_config("[autojoin]\nunknown_key = true\n")
    as_json = cb("autojoin", "--json")
    assert as_json.code == 2
    assert as_json.json()["error"]["code"] == "invalid_config"

    as_claude = cb("autojoin", "--harness", "claude")
    assert as_claude.code == 0
    assert "invalid configuration" in json.loads(as_claude.out)["systemMessage"]

    as_plain = cb("autojoin")
    assert as_plain.code == 0
    assert as_plain.out.startswith("Callboard: invalid configuration")


def test_subprocess_e2e_claude_antigravity_pi_and_away_return(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "workspace/demo2", "https://example.org/demo.git")
    env = _subprocess_env(
        tmp_path,
        extra_env={
            "FAKE_BELLHOP_WHOAMI": "whoami-no-agent.json",
            "FAKE_BELLHOP_SESSIONS": "sessions.json",
            "FAKE_BELLHOP_AGENTS": "agents.json",
        },
    )
    claude = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--harness", "claude", "--wait", "0"],
        input=json.dumps({"cwd": str(repo)}),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert claude.returncode == 0, claude.stderr
    payload = json.loads(claude.stdout)
    assert "joined callboard as `demo2`" in payload["systemMessage"]
    assert "created its project group `group:demo`" in payload["systemMessage"]
    assert not (tmp_path / "data-home/callboard/trace.jsonl").exists()

    away = subprocess.run(
        [sys.executable, "-m", "callboard", "away", "restart"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert away.returncode == 0, away.stderr

    pi_return = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--wait", "0"],
        input=json.dumps({"cwd": str(repo)}),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pi_return.returncode == 0, pi_return.stderr
    assert pi_return.stdout.count("\n") == 1
    assert "This session is on callboard as `demo2`." in pi_return.stdout
    assert "ran `callboard back`" in pi_return.stdout


def test_subprocess_e2e_antigravity_conversation_id_fallback_and_precedence(
    tmp_path: Path,
) -> None:
    capture = tmp_path / "bellhop-env.jsonl"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    bellhop_shim = fake_bin / "bellhop"
    bellhop_shim.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(capture)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'cid': os.environ.get('ANTIGRAVITY_CONVERSATION_ID')}) + '\\n')\n"
        "print(json.dumps({'schema_version': 1, 'status': 'ok', 'warnings': [], "
        "'session': {'session_id': os.environ.get('ANTIGRAVITY_CONVERSATION_ID', 'none'), "
        "'harness': 'antigravity', 'title': 'ag', 'agent': None}}))\n",
        encoding="utf-8",
    )
    bellhop_shim.chmod(0o755)
    repo = _init_repo(tmp_path / "ag-repo", "https://example.org/ag.git")

    env1 = _subprocess_env(tmp_path, extra_path=fake_bin)
    res1 = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--harness", "antigravity", "--wait", "0"],
        input=json.dumps({"conversationId": AGY_SESSION, "cwd": str(repo)}),
        env=env1,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res1.returncode == 0, res1.stderr
    assert (
        "joined callboard as `ag`"
        in json.loads(res1.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    )

    env2 = _subprocess_env(
        tmp_path,
        extra_path=fake_bin,
        extra_env={"ANTIGRAVITY_CONVERSATION_ID": OLD_NATIVE},
    )
    res2 = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--harness", "antigravity", "--wait", "0"],
        input=json.dumps({"conversationId": AGY_SESSION, "cwd": str(repo)}),
        env=env2,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    recorded = [json.loads(line)["cid"] for line in capture.read_text().splitlines()]
    assert recorded == [AGY_SESSION, OLD_NATIVE]


def test_subprocess_e2e_malformed_xdg_config_and_skip_standdown_have_zero_side_effects(
    tmp_path: Path,
) -> None:
    bellhop_log = tmp_path / "bellhop.jsonl"
    env = _subprocess_env(
        tmp_path,
        extra_env={
            "FAKE_BELLHOP_LOG": str(bellhop_log),
            "FAKE_BELLHOP_WHOAMI": "whoami-no-agent.json",
        },
    )
    cfg = tmp_path / "config-home/callboard/config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("[autojoin\nbroken toml\n", encoding="utf-8")

    hook_res = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--harness", "claude"],
        input=json.dumps({"cwd": str(tmp_path)}),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert hook_res.returncode == 0
    assert "invalid configuration" in json.loads(hook_res.stdout)["systemMessage"]
    assert not bellhop_log.exists()
    assert not (tmp_path / "data-home/callboard").exists()

    json_res = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--json"],
        input="",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert json_res.returncode == 2
    assert json.loads(json_res.stdout)["error"]["code"] == "invalid_config"
    assert not bellhop_log.exists()
    assert not (tmp_path / "data-home/callboard").exists()

    cfg.write_text(
        "[autojoin]\n"
        "[[autojoin.skip]]\n"
        'cwd_name_regex = "worker-[0-9a-f]{32}"\n'
        'note = "Dispatcher owns registration."\n',
        encoding="utf-8",
    )
    worker_dir = _init_repo(tmp_path / ("worker-" + "b" * 32), "https://example.org/demo.git")
    before = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--harness", "plain"],
        input=json.dumps({"cwd": str(worker_dir)}),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert before.returncode == 0
    assert before.stdout.strip() == "Callboard: Dispatcher owns registration."
    assert not bellhop_log.exists()
    assert not (tmp_path / "data-home/callboard").exists()

    claim = subprocess.run(
        [
            sys.executable,
            "-m",
            "callboard",
            "join",
            "worker-assigned",
            "--native-session",
            UNNAMED_SESSION,
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert claim.returncode == 0, claim.stderr
    bellhop_log.unlink(missing_ok=True)

    after = subprocess.run(
        [sys.executable, "-m", "callboard", "autojoin", "--harness", "claude"],
        input=json.dumps({"cwd": str(worker_dir)}),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert after.returncode == 0
    assert json.loads(after.stdout)["systemMessage"] == "Callboard: Dispatcher owns registration."
    assert not bellhop_log.exists()
    with closing(sqlite3.connect(tmp_path / "data-home/callboard/callboard.sqlite")) as conn:
        assert conn.execute("SELECT handle, route FROM participants").fetchall() == [
            ("worker-assigned", UNNAMED_SESSION)
        ]


def test_subprocess_e2e_bounds_open_pipe_and_locked_store(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "app")
    env = _subprocess_env(
        tmp_path,
        extra_env={"FAKE_BELLHOP_WHOAMI": "whoami-no-agent.json"},
    )
    r_fd, w_fd = os.pipe()
    started = time.monotonic()
    try:
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "callboard",
                "autojoin",
                "--cwd",
                str(repo),
                "--wait",
                "0",
                "--timeout",
                "1.5",
                "--json",
            ],
            stdin=r_fd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
        ) as process:
            os.close(r_fd)
            r_fd = -1
            assert process.stdout is not None and process.stderr is not None
            assert process.wait(timeout=5.0) == 0
            stdout = process.stdout.read()
            stderr = process.stderr.read()
    finally:
        if r_fd >= 0:
            os.close(r_fd)
        os.close(w_fd)
    elapsed = time.monotonic() - started
    assert stderr == ""
    assert elapsed < 3.0
    assert json.loads(stdout)["outcome"] == "joined"

    r_fd2, w_fd2 = os.pipe()
    os.write(w_fd2, json.dumps({"cwd": str(repo)}).encode("utf-8"))
    started_open_json = time.monotonic()
    try:
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "callboard",
                "autojoin",
                "--wait",
                "0",
                "--timeout",
                "1.5",
                "--json",
            ],
            stdin=r_fd2,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
        ) as process2:
            os.close(r_fd2)
            r_fd2 = -1
            assert process2.stdout is not None and process2.stderr is not None
            assert process2.wait(timeout=5.0) == 0
            stdout2 = process2.stdout.read()
    finally:
        if r_fd2 >= 0:
            os.close(r_fd2)
        os.close(w_fd2)
    assert time.monotonic() - started_open_json < 2.0
    assert json.loads(stdout2)["outcome"] == "already_joined"

    db_path = tmp_path / "data-home/callboard/callboard.sqlite"
    assert (
        subprocess.run(
            [sys.executable, "-m", "callboard", "away", "busy"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        == 0
    )
    blocker = sqlite3.connect(db_path, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    started_locked = time.monotonic()
    try:
        locked = subprocess.run(
            [
                sys.executable,
                "-m",
                "callboard",
                "autojoin",
                "--cwd",
                str(repo),
                "--wait",
                "0",
                "--timeout",
                "0.6",
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert locked.returncode == 0
    assert time.monotonic() - started_locked < 3.0
    locked_data = json.loads(locked.stdout)
    assert locked_data["outcome"] == "already_joined"
    assert locked_data["handle"] == "app"
    assert locked_data["away_ended"] is False
    assert locked_data["warnings"]


def test_subprocess_e2e_bounds_stalled_bellhop_and_git(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "app")
    stalled_bin = tmp_path / "stalled-bin"
    stalled_bin.mkdir()
    stalled_bellhop = stalled_bin / "bellhop"
    stalled_bellhop.write_text(
        f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8"
    )
    stalled_bellhop.chmod(0o755)
    stalled_env = _subprocess_env(tmp_path, extra_path=stalled_bin)
    started_stall = time.monotonic()
    stalled = subprocess.run(
        [
            sys.executable,
            "-m",
            "callboard",
            "autojoin",
            "--cwd",
            str(repo),
            "--wait",
            "0.5",
            "--timeout",
            "0.6",
            "--json",
        ],
        stdin=subprocess.DEVNULL,
        env=stalled_env,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert stalled.returncode == 0
    assert time.monotonic() - started_stall < 3.0
    assert json.loads(stalled.stdout)["outcome"] == "failed"

    stalled_git_bin = tmp_path / "stalled-git-bin"
    stalled_git_bin.mkdir()
    stalled_git = stalled_git_bin / "git"
    stalled_git.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    stalled_git.chmod(0o755)
    git_env = _subprocess_env(
        tmp_path,
        extra_path=stalled_git_bin,
        extra_env={"FAKE_BELLHOP_WHOAMI": "whoami-no-agent.json"},
    )
    (tmp_path / "data-home/callboard/callboard.sqlite").unlink(missing_ok=True)
    started_git = time.monotonic()
    git_res = subprocess.run(
        [
            sys.executable,
            "-m",
            "callboard",
            "autojoin",
            "--cwd",
            str(repo),
            "--wait",
            "0",
            "--timeout",
            "0.6",
            "--json",
        ],
        stdin=subprocess.DEVNULL,
        env=git_env,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert git_res.returncode == 0
    assert time.monotonic() - started_git < 3.0
    assert json.loads(git_res.stdout)["reason"] == "timeout"


def test_in_process_bounded_stdin_git_timeout_and_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bellhop: FakeBellhop
) -> None:
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b'{"cwd": "/work/open"}')
    try:
        with os.fdopen(r_fd, "r", encoding="utf-8") as reader:
            monkeypatch.setattr(sys, "stdin", reader)
            rt = Runtime(os.environ, lambda: CLOCK, lambda: "000000000001", read_stdin)
            got = aj.read_bounded_stdin(rt, time.monotonic() + 0.5)
        assert json.loads(got) == {"cwd": "/work/open"}
    finally:
        os.close(w_fd)

    r_empty, w_empty = os.pipe()
    try:
        with os.fdopen(r_empty, "r", encoding="utf-8") as reader:
            monkeypatch.setattr(sys, "stdin", reader)
            rt = Runtime(os.environ, lambda: CLOCK, lambda: "000000000001", read_stdin)
            got_empty = aj.read_bounded_stdin(rt, time.monotonic() + 0.08)
        assert got_empty == ""
    finally:
        os.close(w_empty)

    stalled_git_dir = tmp_path / "stalled-git"
    stalled_git_dir.mkdir()
    git_bin = stalled_git_dir / "git"
    git_bin.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    git_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stalled_git_dir}{os.pathsep}{os.environ['PATH']}")
    lookup = aj.checkout_of(tmp_path, time.monotonic() + 0.1)
    assert lookup.timed_out is True

    rt_plain = Runtime(os.environ, lambda: CLOCK, lambda: "000000000001", lambda: "")
    bellhop.replay("whoami", "whoami-no-agent.json")
    timed_lookup = aj.run_autojoin(
        rt_plain,
        Config(autojoin=AutojoinConfig(wait_seconds=0.0, timeout=2.0)),
        aj.AutojoinOptions(cwd=str(tmp_path)),
        aj.AutojoinDeps(checkout_of=lambda *_a: aj.CheckoutLookup(None, None, timed_out=True)),
    )
    assert timed_lookup.outcome == "failed"
    assert timed_lookup.reason == "timeout"

    bad_dir = tmp_path / "---"
    invalid_handle = aj.run_autojoin(
        rt_plain,
        Config(autojoin=AutojoinConfig(wait_seconds=0.0, timeout=2.0)),
        aj.AutojoinOptions(cwd=str(bad_dir)),
        aj.AutojoinDeps(checkout_of=lambda *_a: aj.CheckoutLookup(bad_dir, None)),
    )
    assert invalid_handle.outcome == "skipped"
    assert invalid_handle.reason == "invalid_handle"

    monkeypatch.setenv("ANY_FLAG", "yes")
    env_only_cfg = Config(
        autojoin=AutojoinConfig(
            skip=(AutojoinSkipRule(env="ANY_FLAG"),),
        )
    )
    env_skipped = aj.run_autojoin(rt_plain, env_only_cfg, aj.AutojoinOptions(cwd=str(tmp_path)))
    assert env_skipped.outcome == "skipped"
    assert env_skipped.note == aj.DEFAULT_SKIP_NOTE

    monkeypatch.setenv("ANY_FLAG", "")
    assert aj.match_skip_rule(env_only_cfg.autojoin, "plain", tmp_path, os.environ) is None


def test_in_process_away_timeout_store_failure_and_join_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bellhop: FakeBellhop, cb: Callboard
) -> None:
    bellhop.replay("whoami", "whoami.json")
    assert cb("join", "enki").code == 0
    assert cb("away", "break").code == 0

    base_time = time.monotonic()
    clock = [base_time]
    orig_snapshot = aj._store_snapshot

    def snapshot_then_expire(*args: Any, **kwargs: Any) -> Any:
        snap = orig_snapshot(*args, **kwargs)
        clock[0] = base_time + 5.0
        return snap

    monkeypatch.setattr(aj, "_store_snapshot", snapshot_then_expire)
    rt = Runtime(os.environ, lambda: CLOCK, lambda: "000000000001", lambda: "")
    away_to = aj.run_autojoin(
        rt,
        Config(autojoin=AutojoinConfig(timeout=1.0, wait_seconds=0.0)),
        aj.AutojoinOptions(cwd=str(tmp_path)),
        aj.AutojoinDeps(now=lambda: clock[0]),
    )
    assert away_to.outcome == "already_joined"
    assert away_to.handle == "enki"
    assert away_to.away_ended is False
    assert "timed out" in away_to.note

    monkeypatch.setattr(aj, "_store_snapshot", orig_snapshot)
    db = store_path(os.environ)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
        conn.commit()
    too_new = cb("autojoin", "--wait", "0", "--json")
    assert too_new.code == 0
    assert too_new.json()["outcome"] == "failed"
    assert too_new.json()["reason"] == "schema_too_new"

    db.unlink()
    bellhop.replay("whoami", "whoami-no-agent.json")
    repo = _init_repo(tmp_path / "fail-join")
    monkeypatch.setattr(
        aj,
        "join_agent",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            CallboardError("disk full", code="store_unavailable")
        ),
    )
    failed_join = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert failed_join.code == 0
    assert failed_join.json()["outcome"] == "failed"
    assert failed_join.json()["reason"] == "store_unavailable"


def test_review_fixes_deadline_post_back_relative_cwd_and_unreadable_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bellhop: FakeBellhop, cb: Callboard
) -> None:
    now, sleep, sleeps = _make_fake_clock(100.0)
    seen_deadlines: list[tuple[float, float]] = []

    def inspect_whoami(caller: Any, *, strict_deadline: bool = False) -> tuple[BellhopSession, str]:
        assert strict_deadline
        seen_deadlines.append((caller.deadline, caller.budget))
        raise CallboardError("not live", code="not_in_session")

    with monkeypatch.context() as scoped:
        scoped.setattr(aj, "join_whoami", inspect_whoami)
        rt = Runtime(os.environ, lambda: CLOCK, lambda: "000000000001", lambda: "")
        res = aj.run_autojoin(
            rt,
            Config(autojoin=AutojoinConfig(timeout=18.0, wait_seconds=1.0, poll_interval=0.5)),
            aj.AutojoinOptions(cwd=str(tmp_path)),
            aj.AutojoinDeps(now=now, sleep=sleep),
        )
    assert res.outcome == "not_in_session"
    assert sleeps == [0.5, 0.5]
    assert seen_deadlines == [(101.0, 0.0), (101.0, 0.0)]

    bellhop.replay("whoami", "whoami.json")
    assert cb("join", "enki").code == 0
    assert cb("away", "reboot").code == 0
    refresh_budgets: list[float] = []

    def fail_refresh(_conn: Any, _scope: Any, _handle: str, caller: Any, _now: str) -> list[str]:
        refresh_budgets.append(caller.budget)
        raise CallboardError("refresh boom", code="bellhop_failed")

    monkeypatch.setattr(aj, "refresh", fail_refresh)
    after_back = cb("autojoin", "--wait", "0", "--json")
    assert after_back.code == 0
    back_data = after_back.json()
    assert back_data["outcome"] == "already_joined"
    assert back_data["away_ended"] is True
    assert "ran `callboard back`" in back_data["note"]
    assert any("refresh boom" in w for w in back_data["warnings"])
    assert refresh_budgets == [0.0]
    assert rows("SELECT count(*) FROM away") == [(0,)]

    store_path(os.environ).unlink()
    named_no_group = aj.run_autojoin(
        rt,
        Config(autojoin=AutojoinConfig(wait_seconds=0.0, project_group=False)),
        aj.AutojoinOptions(cwd=str(tmp_path)),
        aj.AutojoinDeps(
            checkout_of=lambda *_a: (_ for _ in ()).throw(AssertionError("git should not run"))
        ),
    )
    assert named_no_group.outcome == "joined"
    assert named_no_group.handle == "enki"
    assert named_no_group.group is None

    worker_dir = tmp_path / ("worker-" + "c" * 32)
    worker_dir.mkdir()
    _write_config(
        "[autojoin]\n"
        "[[autojoin.skip]]\n"
        'cwd_name_regex = "worker-[0-9a-f]{32}"\n'
        'note = "Relative dot caught."\n'
    )
    monkeypatch.chdir(worker_dir)
    dot_skip = cb("autojoin", "--cwd", ".", "--json")
    assert dot_skip.code == 0
    assert dot_skip.json()["outcome"] == "skipped"
    assert dot_skip.json()["note"] == "Relative dot caught."

    cfg = config_path(os.environ)
    cfg.write_bytes(b"\xff\xfeinvalid-utf8")
    bad_utf8_hook = cb("autojoin", "--harness", "claude")
    assert bad_utf8_hook.code == 0
    assert "invalid configuration" in json.loads(bad_utf8_hook.out)["systemMessage"]
    bad_utf8_json = cb("autojoin", "--json")
    assert bad_utf8_json.code == 2
    assert bad_utf8_json.json()["error"]["code"] == "invalid_config"

    cfg.unlink()
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")
    rel_xdg_hook = cb("autojoin", "--harness", "plain")
    assert rel_xdg_hook.code == 0
    assert rel_xdg_hook.out.startswith("Callboard: invalid configuration")
    rel_xdg_json = cb("autojoin", "--json")
    assert rel_xdg_json.code == 1
    assert rel_xdg_json.json()["error"]["code"] == "invalid_environment"


def test_first_dm_admitted_agent_autojoins_with_same_handle_receipt_and_away_return(
    tmp_path: Path, ringing: FakeBellhop, cb: Callboard
) -> None:
    ringing.replay("agents", "agents.json")
    seed(("sender", None))
    first_dm = cb("--as", "sender", "dm", "nanna", "wake up for startup", "--json")
    assert first_dm.code == 0, first_dm.err
    first_msg = first_dm.json()["message"]
    msg_id = first_msg["id"]
    first_receipt = first_msg["receipts"][0]
    assert first_receipt["recipient"] == "nanna"
    assert first_receipt["bellhop_id"] == "bh_000000000001"
    assert rows("SELECT handle, kind, route FROM participants ORDER BY handle") == [
        ("nanna", "agent", "nanna"),
        ("sender", "human", None),
    ]

    repo = _init_repo(tmp_path / "nanna")
    ringing.replay("whoami", "whoami-no-agent.json")
    unnamed = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert unnamed.code == 0
    assert unnamed.json()["outcome"] == "joined"
    assert unnamed.json()["handle"] == "nanna-2"
    assert rows("SELECT handle, route FROM participants WHERE handle = 'nanna'") == [
        ("nanna", "nanna")
    ]

    ringing.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": "33333333-3333-4333-8333-333333333333",
                "harness": "codex",
                "title": "nanna",
                "agent": "nanna",
            },
        },
    )
    started = cb("autojoin", "--harness", "codex", "--cwd", str(repo), "--wait", "0", "--json")
    assert started.code == 0
    started_data = started.json()
    assert started_data["outcome"] == "already_joined"
    assert started_data["handle"] == "nanna"
    assert started_data["route"] == "nanna"
    assert started_data["existing"] is True
    assert started_data["away_ended"] is False

    receipts_before = cb("--as", "sender", "receipts", msg_id, "--json")
    assert receipts_before.code == 0
    assert receipts_before.json()["receipts"][0]["recipient"] == "nanna"
    assert receipts_before.json()["receipts"][0]["bellhop_id"] == "bh_000000000001"
    assert receipts_before.json()["receipts"][0]["read_at"] is None

    inbox = cb("inbox", "--json")
    assert inbox.code == 0
    assert inbox.json()["conversations"][0]["ref"] == "@sender"
    assert inbox.json()["conversations"][0]["unread"] == 1
    read_first = cb("read", "@sender", "--json")
    assert read_first.code == 0
    assert [m["body"] for m in read_first.json()["messages"]] == ["wake up for startup"]
    receipts_after = cb("--as", "sender", "receipts", msg_id, "--json")
    assert receipts_after.json()["receipts"][0]["read_at"] is not None

    assert cb("away", "restarting", "--json").code == 0
    held_dm = cb("--as", "sender", "dm", "nanna", "held while away", "--json")
    assert held_dm.code == 0
    assert held_dm.json()["message"]["receipts"][0]["ping"] == "hold"

    returned = cb("autojoin", "--harness", "codex", "--cwd", str(repo), "--wait", "0", "--json")
    assert returned.code == 0
    ret_data = returned.json()
    assert ret_data["outcome"] == "already_joined"
    assert ret_data["handle"] == "nanna"
    assert ret_data["route"] == "nanna"
    assert ret_data["existing"] is True
    assert ret_data["away_ended"] is True
    assert "ran `callboard back`" in ret_data["note"]
    assert rows("SELECT count(*) FROM away") == [(0,)]

    read_held = cb("read", "@sender", "--json")
    assert read_held.code == 0
    assert [m["body"] for m in read_held.json()["messages"]] == ["held while away"]


@pytest.mark.parametrize(
    "extra_row",
    [
        {"session_id": "ses_example", "agent": None, "harness": "opencode", "reachable": True},
        {"session_id": "fut_123", "agent": None, "harness": "future-harness", "reachable": True},
    ],
)
def test_autojoin_reclaims_with_unrelated_new_harness_session(
    tmp_path: Path, bellhop: FakeBellhop, cb: Callboard, extra_row: dict[str, Any]
) -> None:
    bellhop.replay("whoami", "whoami-no-agent.json")
    sessions = json.loads((Path(__file__).parent / "contract" / "sessions.json").read_text())
    sessions["sessions"].append(extra_row)
    bellhop.respond("sessions", sessions)
    bellhop.replay("agents", "agents.json")
    repo = _init_repo(tmp_path / "app")
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "app", "agent", OLD_NATIVE, CLOCK, Session(native_route=OLD_NATIVE))
    _write_config('auto_reclaim_handles = ["app"]\n[autojoin]\nwait_seconds = 0\n')
    result = cb("autojoin", "--cwd", str(repo), "--no-group", "--json")
    assert result.code == 0
    assert result.json()["outcome"] == "joined"
    assert result.json()["handle"] == "app"
    assert result.json()["route"] == UNNAMED_SESSION


@pytest.mark.parametrize(
    ("claimant_harness", "claimant_id", "extra_rows"),
    [
        (
            "codex",
            UNNAMED_SESSION,
            [{"session_id": OLD_NATIVE, "agent": None, "harness": "opencode", "reachable": False}],
        ),
        (
            "codex",
            UNNAMED_SESSION,
            [{"session_id": "ses_bad", "agent": None, "harness": "", "reachable": True}],
        ),
        ("opencode", "ses_example", []),
        ("future-harness", UNNAMED_SESSION, []),
    ],
)
def test_autojoin_does_not_reclaim_on_new_harness_collision_malformed_or_unsupported_claimant(
    tmp_path: Path,
    bellhop: FakeBellhop,
    cb: Callboard,
    claimant_harness: str,
    claimant_id: str,
    extra_rows: list[dict[str, Any]],
) -> None:
    sessions = json.loads((Path(__file__).parent / "contract" / "sessions.json").read_text())
    sessions["sessions"] = [
        row for row in sessions["sessions"] if row["session_id"] != UNNAMED_SESSION
    ]
    sessions["sessions"].append(
        {"session_id": claimant_id, "agent": None, "harness": claimant_harness, "reachable": True}
    )
    sessions["sessions"].extend(extra_rows)
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {"session_id": claimant_id, "agent": None, "harness": claimant_harness},
        },
    )
    bellhop.respond("sessions", sessions)
    bellhop.replay("agents", "agents.json")
    repo = _init_repo(tmp_path / "app")
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "app", "agent", OLD_NATIVE, CLOCK, Session(native_route=OLD_NATIVE))
    _write_config('auto_reclaim_handles = ["app"]\n[autojoin]\nwait_seconds = 0\n')
    result = cb("autojoin", "--cwd", str(repo), "--no-group", "--json")
    assert result.code == 0
    assert result.json()["outcome"] == "joined"
    assert result.json()["handle"] == "app-2"
    assert result.json()["route"] == claimant_id
    assert rows("SELECT route FROM participants WHERE handle = 'app'") == [(OLD_NATIVE,)]


def test_opencode_autojoin_skip_both_orders_and_preserves_existing_binding(
    tmp_path: Path, cb: Callboard, bellhop: FakeBellhop
) -> None:
    opencode_a = "ses_d3f46b477ffeeADQSrdcZDDo7w"
    opencode_b = "ses_d3f46b46dffe3el0gT0Qja9v6z"
    cfg = config_path(os.environ)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        "[autojoin]\n"
        "[[autojoin.skip]]\n"
        'cwd_name_regex = "worker-[0-9a-f]{8}"\n'
        'note = "Dispatcher owns registration."\n',
        encoding="utf-8",
    )
    worker_dir = _init_repo(tmp_path / "worker-deadbeef", "https://example.org/demo.git")
    normal_dir = _init_repo(tmp_path / "demo", "https://example.org/demo.git")

    before = cb("autojoin", "--cwd", str(worker_dir), "--wait", "0", "--json")
    assert before.code == 0
    assert (before.json()["outcome"], before.json()["reason"]) == ("skipped", "skip_rule")
    assert bellhop.calls() == []
    assert not store_path(os.environ).exists()

    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": opencode_a,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    claimed = cb("join", "assigned-a", "--native-session", opencode_a, "--json")
    assert claimed.code == 0

    after = cb("autojoin", "--cwd", str(worker_dir), "--wait", "0", "--json")
    assert after.code == 0
    assert (after.json()["outcome"], after.json()["reason"]) == ("skipped", "skip_rule")
    assert rows("SELECT handle, route FROM participants") == [("assigned-a", opencode_a)]

    unskipped_existing = cb("autojoin", "--cwd", str(normal_dir), "--wait", "0", "--json")
    assert unskipped_existing.code == 0
    assert unskipped_existing.json()["outcome"] == "already_joined"
    assert unskipped_existing.json()["handle"] == "assigned-a"
    assert unskipped_existing.json()["route"] == opencode_a
    assert unskipped_existing.json()["existing"] is True
    assert rows("SELECT handle, route FROM participants") == [("assigned-a", opencode_a)]

    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": opencode_b,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    unskipped_new = cb("autojoin", "--cwd", str(normal_dir), "--wait", "0", "--json")
    assert unskipped_new.code == 0
    assert unskipped_new.json()["outcome"] == "joined"
    assert unskipped_new.json()["handle"] == "demo"
    assert unskipped_new.json()["route"] == opencode_b
    assert rows("SELECT handle, route FROM participants ORDER BY handle") == [
        ("assigned-a", opencode_a),
        ("demo", opencode_b),
    ]
    assert rows("SELECT native_route FROM binding_guard WHERE handle = 'demo'") == [(opencode_b,)]


def test_opencode_autojoin_does_not_resolve_or_displace_existing_named_participant(
    tmp_path: Path, cb: Callboard, bellhop: FakeBellhop
) -> None:
    shared = "sesabc123"
    named_whoami = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "session": {
            "session_id": UNNAMED_SESSION,
            "harness": "codex",
            "title": None,
            "agent": shared,
        },
    }
    bellhop.respond("whoami", named_whoami)
    assert cb("join", shared, "--json").code == 0

    repo = _init_repo(tmp_path / "demo", "https://example.org/demo.git")
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": shared,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    started = time.monotonic()
    res = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    elapsed = time.monotonic() - started
    assert res.code == 0
    assert elapsed < 3.0
    assert res.json()["outcome"] == "conflict"
    assert res.json()["reason"] == "handle_taken"
    assert shared in res.json()["note"]
    assert rows("SELECT handle, route FROM participants") == [(shared, shared)]
    assert rows("SELECT handle, native_route FROM binding_guard WHERE handle = ?", shared) == [
        (shared, None)
    ]


def test_opencode_autojoin_fails_closed_on_warning_whoami_and_ends_away_on_existing(
    tmp_path: Path, cb: Callboard, bellhop: FakeBellhop
) -> None:
    opencode_id = "ses_d3f46b477ffeeADQSrdcZDDo7w"
    repo = _init_repo(tmp_path / "demo", "https://example.org/demo.git")
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": ["incomplete discovery"],
            "session": {
                "session_id": opencode_id,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    warned = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert warned.code == 0
    assert (warned.json()["outcome"], warned.json()["reason"]) == ("failed", "identity_not_found")
    assert not store_path(os.environ).exists()

    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": opencode_id,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    assert cb("join", "worker-a", "--native-session", opencode_id, "--json").code == 0
    assert cb("away", "restarting", "--json").code == 0
    returned = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--json")
    assert returned.code == 0
    assert (
        returned.json()["outcome"],
        returned.json()["handle"],
        returned.json()["existing"],
        returned.json()["away_ended"],
    ) == ("already_joined", "worker-a", True, True)
    assert rows("SELECT count(*) FROM away") == [(0,)]


def test_autojoin_preserves_away_for_configured_away_ring_recipient_on_existing_rejoin_and_rebind(
    tmp_path: Path, cb: Callboard, bellhop: FakeBellhop
) -> None:
    _write_config(
        'auto_reclaim_handles = ["helper"]\n\n'
        "[[away.allow_group_rings]]\n"
        'sender = "bridge"\n'
        'group = "topic"\n'
        'recipient = "helper"\n'
    )
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": NAMED_SESSION,
                "harness": "claude",
                "title": "helper",
                "agent": "helper",
            },
        },
    )
    assert cb("join", "helper").code == 0
    assert cb("--as", "helper", "away", "focus").code == 0

    existing = cb("autojoin", "--wait", "0", "--json")
    assert existing.code == 0
    existing_data = existing.json()
    assert (
        existing_data["outcome"],
        existing_data["handle"],
        existing_data["existing"],
        existing_data["away_ended"],
    ) == ("already_joined", "helper", True, False)
    assert "remains marked away" in existing_data["note"]
    assert rows("SELECT handle, note FROM away") == [("helper", "focus")]

    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE participants SET pruned_at = ? WHERE handle = 'helper'", (CLOCK,))
        conn.commit()
    rejoined = cb("autojoin", "--wait", "0", "--no-group", "--json")
    assert rejoined.code == 0
    rejoined_data = rejoined.json()
    assert (
        rejoined_data["outcome"],
        rejoined_data["handle"],
        rejoined_data["existing"],
        rejoined_data["away_ended"],
    ) == ("joined", "helper", False, False)
    assert "remains marked away" in rejoined_data["note"]
    assert rows("SELECT handle, note FROM away") == [("helper", "focus")]

    store_path(os.environ).unlink()
    repo = _init_repo(tmp_path / "helper", "https://example.org/helper.git")
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": OLD_NATIVE,
                "harness": "claude",
                "title": "helper",
                "agent": None,
            },
        },
    )
    assert cb("join", "helper").code == 0
    assert cb("--as", "helper", "away", "focus").code == 0
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": UNNAMED_SESSION,
                "harness": "claude",
                "title": "helper",
                "agent": None,
            },
        },
    )
    bellhop.respond(
        "sessions",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "sessions": [
                {
                    "session_id": UNNAMED_SESSION,
                    "harness": "claude",
                    "title": "helper",
                    "cwd": str(repo),
                    "agent": None,
                }
            ],
        },
    )
    bellhop.respond(
        "agents",
        {"schema_version": 1, "status": "ok", "warnings": [], "agents": []},
    )
    rebound = cb("autojoin", "--cwd", str(repo), "--wait", "0", "--no-group", "--json")
    assert rebound.code == 0
    rebound_data = rebound.json()
    assert (
        rebound_data["outcome"],
        rebound_data["handle"],
        rebound_data["route"],
        rebound_data["away_ended"],
    ) == ("joined", "helper", UNNAMED_SESSION, False)
    assert "remains marked away" in rebound_data["note"]
    assert rows("SELECT handle, note FROM away") == [("helper", "focus")]

    explicit_back = cb("--as", "helper", "back", "--json")
    assert explicit_back.code == 0
    assert explicit_back.json()["was_away"] is True
    assert rows("SELECT count(*) FROM away") == [(0,)]

    bellhop.replay("whoami", "whoami.json")
    assert cb("join", "enki").code == 0
    assert cb("--as", "enki", "away", "other").code == 0
    other_returned = cb("autojoin", "--wait", "0", "--json")
    assert other_returned.code == 0
    assert other_returned.json()["away_ended"] is True
    assert rows("SELECT count(*) FROM away") == [(0,)]
