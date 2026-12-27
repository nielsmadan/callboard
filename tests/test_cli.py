import io
import json
import os
import re
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

from callboard import __version__
from callboard.bellhop_client import caller_for
from callboard.cli import main, random_token, read_stdin, utc_now
from callboard.cli.parsing import json_requested
from callboard.models import Runtime
from callboard.paths import data_dir


def test_version_prints_the_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0
    assert capsys.readouterr().out == f"callboard {__version__}\n"


def test_missing_command_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert capsys.readouterr().err == "callboard: missing command; see callboard --help\n"


def test_unknown_option_in_json_mode_prints_the_error_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--bogus", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 2,
        "error": {"code": "usage", "message": "unrecognized arguments: --bogus --json"},
    }


def test_json_flag_after_terminator_does_not_enable_json_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert json_requested(["dm", "ghost", "--", "--json"]) is False
    assert json_requested(["--", "--json"]) is False
    assert json_requested(["--bogus", "--json"]) is True
    assert json_requested(["dm", "--json", "ghost", "--", "hi"]) is True
    assert json_requested(["dm", "--json", "ghost", "--", "--json"]) is True

    assert main(["dm", "--bogus", "--", "--json"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "callboard: unrecognized arguments: --bogus\n"

    assert main(["dm", "--json", "--bogus", "--", "hi"]) == 2
    out, err = capsys.readouterr()
    assert err == ""
    assert json.loads(out) == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 2,
        "error": {"code": "usage", "message": "unrecognized arguments: --bogus"},
    }

    assert main(["--as", "enki", "dm", "ghost", "--", "--json"]) == 3
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("callboard: ")

    assert main(["--as", "enki", "dm", "--json", "ghost", "--", "--json"]) == 3
    out, err = capsys.readouterr()
    assert err == ""
    assert json.loads(out)["error"]["code"] == "unknown_handle"


def test_module_entry_point_runs_the_cli() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "callboard", "--version"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ},
    )
    assert (result.returncode, result.stdout) == (0, f"callboard {__version__}\n")


def test_interrupt_exits_130_and_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*_args: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("callboard.cli.run", interrupted)
    assert main(["who"]) == 130
    assert capsys.readouterr() == ("", "callboard: interrupted\n")
    assert main(["who", "--json"]) == 130
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 130,
        "error": {"code": "interrupted", "message": "interrupted"},
    }


def test_a_closed_stdout_exits_quietly() -> None:
    script = (
        "import sys, callboard.cli as cli\n"
        "def broken(*_args):\n"
        "    raise BrokenPipeError\n"
        "cli.run = broken\n"
        "sys.exit(cli.main(['who']))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert (result.returncode, result.stdout, result.stderr) == (1, "", "")


def test_utc_now_is_iso_8601_utc_to_the_second() -> None:
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", utc_now())


def test_random_tokens_are_12_hex_characters() -> None:
    assert re.fullmatch(r"[0-9a-f]{12}", random_token())


def test_stdin_is_read_unless_it_is_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    piped = io.StringIO("piped text\n")
    monkeypatch.setattr(sys, "stdin", piped)
    assert read_stdin() == "piped text\n"
    terminal = io.StringIO("typed")
    monkeypatch.setattr(terminal, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdin", terminal)
    assert read_stdin() == ""


def test_an_unexpected_failure_still_prints_one_envelope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: object) -> int:
        raise OverflowError("int too large")

    monkeypatch.setattr("callboard.cli.run", broken)
    assert main(["history", "@x", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 1,
        "error": {
            "code": "internal_error",
            "message": "internal error: OverflowError: int too large",
        },
    }
    assert main(["history", "@x"]) == 1
    assert capsys.readouterr() == ("", "callboard: internal error: OverflowError: int too large\n")


@pytest.mark.parametrize(
    ("argv", "flag"),
    [
        (["--vers"], "--vers"),
        (["history", "@x", "--lim", "3"], "--lim"),
        (["read", "@x", "--pe"], "--pe"),
        (["doctor", "--js"], "--js"),
    ],
)
def test_abbreviated_flags_are_refused(
    argv: list[str], flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 2
    assert f"unrecognized arguments: {flag}" in capsys.readouterr().err


def test_environment_values_stay_out_of_reprs() -> None:
    env = {"SECRET_TOKEN": "s3cr3t-value"}
    runtime = Runtime(env, lambda: "", lambda: "", lambda: "")
    caller = caller_for(["bellhop"], env, 20.0)
    assert "s3cr3t-value" not in repr(runtime) + repr(caller)


def test_version_without_installed_metadata_is_unknown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(_name: str) -> str:
        raise PackageNotFoundError(_name)

    monkeypatch.setattr("callboard.cli.dispatch.version", missing)
    assert main(["--version"]) == 0
    assert capsys.readouterr().out == "callboard 0+unknown\n"


def test_reclaim_inspection_does_not_trace_with_production_tracer(
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = data_dir(os.environ)
    assert main(["doctor", "--reclaim-handle", "desk", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["reclaim"]["provenance"] == "no_binding"
    assert not directory.exists()
    directory.mkdir(parents=True)
    trace = directory / "trace.jsonl"
    trace.write_bytes(b"existing trace\n")
    assert main(["doctor", "--reclaim-handle=desk", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["reclaim"]["provenance"] == "no_binding"
    assert trace.read_bytes() == b"existing trace\n"
    for args in (
        ["doctor", "--reclaim-handle", "--json"],
        ["doctor", "--reclaim-handle=desk", "unexpected", "--json"],
    ):
        assert main(args) == 2
        capsys.readouterr()
        assert trace.read_bytes() == b"existing trace\n"
    assert sorted(p.name for p in Path(directory).iterdir()) == ["trace.jsonl"]
