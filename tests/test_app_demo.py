import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "app" / "scripts" / "demo.py"
TOOLS = [shutil.which("just"), shutil.which("uv")]


def run_demo(
    target: Path, *args: str, temp_root: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": os.defpath}
    if temp_root is not None:
        env["TMPDIR"] = str(temp_root)
    return subprocess.run(
        [
            sys.executable,
            str(DEMO),
            "--callboard",
            f"{shlex.quote(sys.executable)} -m callboard",
            "--target",
            str(target),
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def admin_reply(target: Path, *args: str) -> dict[str, Any]:
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("CALLBOARD_")},
        "HOME": str(target),
        "XDG_DATA_HOME": str(target / "data"),
        "XDG_CONFIG_HOME": str(target / "config"),
        "XDG_STATE_HOME": str(target / "state"),
    }
    done = subprocess.run(
        [sys.executable, "-m", "callboard", "admin", *args, "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    reply: dict[str, Any] = json.loads(done.stdout)
    return reply


def admin_conversations(target: Path) -> list[dict[str, object]]:
    conversations: list[dict[str, object]] = admin_reply(
        target, "conversations", "--include-archived"
    )["conversations"]
    return conversations


def test_small_demo_seeds_its_conversations_and_messages(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    done = run_demo(target, "--small")
    assert done.returncode == 0, done.stderr
    conversations = admin_conversations(target)
    kinds = sorted(str(conversation["id"]).split(":")[0] for conversation in conversations)
    assert kinds == ["dm", "group", "group"]
    assert sum(int(str(conversation["messages"])) for conversation in conversations) == 6
    assert f"Store folder: {target / 'data'}" in done.stdout


def test_full_demo_seeds_local_and_federated_conversations(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    done = run_demo(target)
    assert done.returncode == 0, done.stderr
    conversations = admin_conversations(target)
    kinds = sorted(str(conversation["id"]).split(":")[0] for conversation in conversations)
    assert kinds == ["dm"] * 5 + ["group"] * 4
    assert sum(int(str(conversation["messages"])) for conversation in conversations) == 70
    archived = [str(c["id"]) for c in conversations if c["archived"]]
    assert archived == ["group:design"]
    assert {
        c["id"]: (c["open"], c["remote_open"]) for c in conversations if c["kind"] == "group"
    } == {
        "group:ops": (False, False),
        "group:release": (True, False),
        "group:design": (False, False),
        "group:studio/handoff": (False, True),
    }
    assert f"callboard path: {shlex.quote(sys.executable)} -m callboard" in done.stdout
    dm = admin_reply(target, "history", "dm:enki:studio/alex")["messages"]
    assert [message["sender"] for message in dm] == ["studio/alex", "enki", "enki", "enki"]
    assert [message["deliveries"][0]["delivery"]["state"] for message in dm] == [
        "received",
        "received",
        "failed",
        "queued",
    ]
    incoming, accepted, pending = admin_reply(target, "history", "group:studio/handoff")["messages"]
    assert incoming["sender"] == "studio/alex"
    assert accepted["submission"]["state"] == "received"
    assert accepted["deliveries"] == [
        {
            "recipient": "workshop/maya",
            "delivery": {"state": "failed", "error": "membership_ended_unconfirmed"},
        }
    ]
    assert pending["submission"]["state"] == "queued"


def test_small_demo_archives_nothing(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    assert run_demo(target, "--small").returncode == 0
    assert [c["id"] for c in admin_conversations(target) if c["archived"]] == []


def test_demo_wipes_a_previous_demo_store(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    assert run_demo(target, "--small").returncode == 0
    assert run_demo(target, "--small").returncode == 0
    assert sum(int(str(c["messages"])) for c in admin_conversations(target)) == 6


def test_demo_refuses_to_wipe_a_folder_it_did_not_create(tmp_path: Path) -> None:
    target = tmp_path / "other-work"
    target.mkdir()
    (target / "keep.txt").write_text("mine", encoding="utf-8")
    done = run_demo(target, "--small")
    assert done.returncode != 0
    assert "not a demo store" in done.stderr
    assert (target / "keep.txt").read_text(encoding="utf-8") == "mine"


def test_demo_refuses_a_target_that_climbs_out_of_the_build_dir(tmp_path: Path) -> None:
    done = run_demo(ROOT / "app" / "build" / ".." / "demo-escape", "--small", temp_root=tmp_path)
    assert done.returncode != 0
    assert "refusing target" in done.stderr
    assert not (ROOT / "app" / "demo-escape").exists()


def test_demo_refuses_a_target_outside_the_build_and_temp_dirs(tmp_path: Path) -> None:
    done = run_demo(ROOT / "docs" / "demo-never-created", "--small", temp_root=tmp_path)
    assert done.returncode != 0
    assert "refusing target" in done.stderr
    assert not (ROOT / "docs" / "demo-never-created").exists()


def test_demo_refuses_a_target_that_is_a_file(tmp_path: Path) -> None:
    target = tmp_path / "notes.txt"
    target.write_text("mine", encoding="utf-8")
    done = run_demo(target, "--small")
    assert done.returncode == 1
    assert done.stderr == f"demo: refusing to wipe {target.resolve()}; it is not a demo store\n"
    assert target.read_text(encoding="utf-8") == "mine"


def test_demo_reports_a_callboard_command_it_cannot_run(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-callboard"
    done = run_demo(tmp_path / "demo", "--small", "--callboard", str(missing))
    assert done.returncode == 1
    assert done.stderr.startswith(f"demo: cannot run {missing} join niels --human --json: ")


@pytest.mark.skipif(None in TOOLS, reason="needs just and uv")
def test_just_app_demo_keeps_a_quoted_callboard_command_whole(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    command = f"{shlex.quote(sys.executable)} -m callboard"
    tools = [str(Path(str(tool)).parent) for tool in TOOLS]
    done = subprocess.run(
        ["just", "app", "demo", "--small", "--target", str(target), "--callboard", command],
        cwd=ROOT,
        env={**os.environ, "PATH": os.pathsep.join([*tools, os.defpath])},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert f"Settings -> callboard path: {command}" in done.stdout
    assert len(admin_conversations(target)) == 3


def test_demo_rejects_an_unreadable_callboard_command_before_wiping(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    assert run_demo(target, "--small").returncode == 0
    done = run_demo(target, "--small", "--callboard", "'unclosed")
    assert done.returncode == 1
    assert done.stderr == "demo: cannot read --callboard 'unclosed: No closing quotation\n"
    assert sum(int(str(c["messages"])) for c in admin_conversations(target)) == 6


def test_full_demo_checks_the_selected_callboard_before_replacing_data(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    assert run_demo(target, "--small").returncode == 0
    old = tmp_path / "legacy_callboard.py"
    old.write_text(
        """import os
import runpy
import sqlite3
import sys
from pathlib import Path

if sys.argv[1] == 'admin':
    path = Path(os.environ['XDG_DATA_HOME']) / 'callboard' / 'callboard.sqlite'
    with sqlite3.connect(path) as conn:
        version, = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if int(version) > 3:
        raise SystemExit('schema_too_new')
runpy.run_module('callboard', run_name='__main__')
""",
        encoding="utf-8",
    )
    done = run_demo(target, "--callboard", shlex.join([sys.executable, str(old)]))
    assert done.returncode == 1
    assert done.stderr.endswith(
        " failed: schema_too_new\ndemo: use the checkout's callboard for the full demo or --small for local data\n"
    )
    assert sum(int(str(c["messages"])) for c in admin_conversations(target)) == 6


def test_full_demo_preserves_data_when_the_selected_callboard_upgrades_its_store(
    tmp_path: Path,
) -> None:
    target = tmp_path / "demo"
    assert run_demo(target, "--small").returncode == 0
    newer = tmp_path / "newer_callboard.py"
    newer.write_text(
        """import os
from contextlib import closing
from callboard.paths import store_path
from callboard.store import open_store

with closing(open_store(store_path(os.environ))) as conn:
    conn.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'schema_version'")
print('{"status": "ok"}')
""",
        encoding="utf-8",
    )
    done = run_demo(target, "--callboard", shlex.join([sys.executable, str(newer)]))
    assert done.returncode == 1
    assert "is newer than this callboard supports" in done.stderr
    assert "or --small for local data" in done.stderr
    assert sum(int(str(c["messages"])) for c in admin_conversations(target)) == 6


def test_demo_reports_the_error_a_failing_callboard_prints_on_stdout(tmp_path: Path) -> None:
    script = tmp_path / "failing"
    script.write_text('#!/bin/sh\necho \'{"error": "boom"}\'\nexit 1\n', encoding="utf-8")
    script.chmod(0o755)
    done = run_demo(tmp_path / "demo", "--small", "--callboard", str(script))
    assert done.returncode == 1
    assert done.stderr.endswith(' failed: {"error": "boom"}\n')


def test_demo_reports_a_callboard_that_prints_no_json(tmp_path: Path) -> None:
    done = run_demo(tmp_path / "demo", "--small", "--callboard", "true")
    assert done.returncode == 1
    assert done.stderr.startswith("demo: true join niels --human --json printed no JSON: ")
