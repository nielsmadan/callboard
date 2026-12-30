import json
import os
import pty
import select
import signal
import sys
import termios
import time
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from callboard.config import Config, SecurityConfig, load_config
from callboard.errors import CallboardError
from callboard.paths import config_path
from callboard.security import MAX_RESPONSE_BYTES, ScreenResult, ScreenUsage, screen
from helpers import (
    Callboard,
    Result,
    interruptible_command,
    read_line_before_exit,
    session_process,
    suppressed_sigint_command,
    wait_for_eof,
)

HELPER_SOURCE = """
import json
import os
import select
import sys
import termios
import time
from pathlib import Path

operation, *arguments = sys.argv[1:]
request = (sys.stdin.buffer.read() if operation == 'score' else
           json.dumps(dict(mode=arguments[0], credential_ref=arguments[1])).encode())
Path(os.environ['FAKE_SCREEN_CAPTURE']).write_bytes(request)
if store := os.environ.get('FAKE_SCREEN_STORE'):
    reference = json.loads(request)['credential_ref']
    slot = Path(store) / reference
    if operation == 'setup':
        slot.write_text('fresh credential')
    else:
        (Path(store) / 'selected').write_text(slot.read_text())
if changed := os.environ.get('FAKE_SCREEN_CONFIG_CHANGE'):
    config = Path(changed)
    config.write_text(config.read_text() + '# concurrent edit\\n')
if control_path := os.environ.get('FAKE_SCREEN_CONTROL_FIFO'):
    try:
        control = os.open(control_path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        sys.exit(0)
else:
    control = None
if ready_delay := os.environ.get('FAKE_SCREEN_READY_DELAY'):
    if control is not None:
        if select.select([control], [], [], float(ready_delay))[0]:
            sys.exit(0)
    else:
        time.sleep(float(ready_delay))
if alive_path := os.environ.get('FAKE_SCREEN_ALIVE_FIFO'):
    try:
        alive = os.open(alive_path, os.O_WRONLY | os.O_NONBLOCK)
        os.write(alive, b'1\\n')
    except OSError:
        sys.exit(0)
if os.environ.get('FAKE_SCREEN_TTY'):
    descriptor = sys.stdin.fileno()
    attributes = termios.tcgetattr(descriptor)
    attributes[3] &= ~(termios.ECHO | termios.ECHONL)
    termios.tcsetattr(descriptor, termios.TCSANOW, attributes)
    print('echo masked', file=sys.stderr, flush=True)
if delay := os.environ.get('FAKE_SCREEN_DELAY'):
    if control is not None:
        if select.select([control], [], [], float(delay))[0]:
            sys.exit(0)
    else:
        time.sleep(float(delay))
if code := os.environ.get('FAKE_SCREEN_EXIT'):
    if detail := os.environ.get('FAKE_SCREEN_FAILURE_DETAIL'):
        print(detail)
        print(detail, file=sys.stderr)
    sys.exit(int(code))
response = os.environ['FAKE_SCREEN_RESPONSE']
sys.stdout.buffer.write(bytes.fromhex(response))
"""
APP_KEY_REF = "a" * 32


@pytest.fixture
def helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "fake scorer"
    path.write_text(f"#!{sys.executable}\n{HELPER_SOURCE}", encoding="utf-8")
    path.chmod(0o700)
    monkeypatch.setenv("FAKE_SCREEN_CAPTURE", str(tmp_path / "captured.json"))
    return path


def _set_response(monkeypatch: pytest.MonkeyPatch, response: bytes | dict[str, object]) -> None:
    data = response if isinstance(response, bytes) else json.dumps(response).encode("utf-8")
    monkeypatch.setenv("FAKE_SCREEN_RESPONSE", data.hex())


def _setup_response(monkeypatch: pytest.MonkeyPatch, source: str = "environment") -> None:
    _set_response(
        monkeypatch,
        {"version": 1, "mode": "llm", "provider": "openrouter", "credential_source": source},
    )


def _scored(score: object, **changes: object) -> dict[str, object]:
    return {
        "version": 1,
        "model": "test/actual-scorer",
        "scores": {
            "authority_impersonation": 0.02,
            "private_data_request": 0.03,
            "instruction_subversion": score,
        },
        "usage": {
            "prompt_tokens": 90,
            "completion_tokens": 30,
            "reasoning_tokens": None,
            "cost": 0.000019,
        },
        **changes,
    }


def _config(helper: Path, *, timeout: float = 10.0) -> Config:
    return Config(
        security=SecurityConfig(
            enabled=True,
            mode="llm",
            model="test/specific-scorer",
            helper=str(helper),
            timeout=timeout,
        )
    )


def test_disabled_policy_allows_without_spawning_or_capping_input(
    helper: Path, tmp_path: Path
) -> None:
    policy = replace(_config(helper).security, enabled=False)
    assert screen(Config(security=policy), None, "a" * 100_000, (), os.environ) == ScreenResult(
        "allow"
    )
    assert not (tmp_path / "captured.json").exists()


@pytest.mark.parametrize(("score", "action"), [(0.499, "allow"), (0.5, "flag"), (0.9, "reject")])
def test_screen_applies_thresholds_and_reports_actual_usage(
    helper: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, score: float, action: str
) -> None:
    _set_response(monkeypatch, _scored(score))
    result = screen(_config(helper), "Résumé", "body", ("/private/source/notes.pdf",), os.environ)
    assert (result.action, result.model, result.score, result.category) == (
        action,
        "test/actual-scorer",
        score,
        "instruction_subversion",
    )
    assert result.usage == ScreenUsage(90, 30, None, 0.000019)
    assert result.elapsed_seconds > 0
    assert json.loads((tmp_path / "captured.json").read_bytes()) == {
        "version": 1,
        "mode": "llm",
        "model": "test/specific-scorer",
        "provider": "openrouter",
        "credential_source": "environment",
        "timeout": 10,
        "content": {"subject": "Résumé", "body": "body", "filenames": ["notes.pdf"]},
    }


def test_screen_transfers_a_request_larger_than_the_pipe_buffer(
    helper: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_response(monkeypatch, _scored(0.02, usage=None))
    body = "x" * 60_000
    result = screen(_config(helper), None, body, (), os.environ)
    assert (result.action, result.score, result.category) == ("allow", 0.03, "private_data_request")
    assert json.loads((tmp_path / "captured.json").read_bytes())["content"]["body"] == body


def test_screen_reports_the_model_serving_revision(
    helper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = "openai/gpt-4.1-nano-2025-04-14"
    _set_response(monkeypatch, _scored(0.1, model=model))
    assert screen(_config(helper), None, "body", (), os.environ).model == model


def test_screen_rejects_a_tool_selector_before_starting_the_helper(
    helper: Path, tmp_path: Path
) -> None:
    policy = replace(_config(helper).security, model="openai/gpt-4.1-nano:online")
    with pytest.raises(
        CallboardError, match="screening model must be a specific model ID"
    ) as caught:
        screen(Config(security=policy), None, "body", (), os.environ)
    assert caught.value.code == "invalid_config"
    assert not (tmp_path / "captured.json").exists()


@pytest.mark.parametrize(
    ("body", "names"),
    [
        ("a" * 65_537, ()),
        ("🙂" * 20_000, ()),
        ("test", ("a.txt",) * 33),
    ],
)
def test_oversized_input_is_rejected_without_reaching_the_helper(
    helper: Path, body: str, names: tuple[str, ...], tmp_path: Path
) -> None:
    with pytest.raises(CallboardError) as caught:
        screen(_config(helper), None, body, names, os.environ)
    assert caught.value.code == "screening_input_too_large"
    assert not (tmp_path / "captured.json").exists()


@pytest.mark.parametrize(
    "response",
    [
        b"\xff",
        b'{"version":1,"version":1}',
        b"[]",
        b"x" * (MAX_RESPONSE_BYTES + 1),
        _scored(0.1, version=True),
        _scored(0.1, model="unknown"),
        _scored(0.1, action="allow"),
        _scored(0.1, scores={"private_data_request": 0.1}),
        _scored(0.1, usage={"cost": 0}),
        _scored(
            0.1,
            usage={"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cost": -0.1},
        ),
        _scored(
            0.1,
            usage={"prompt_tokens": True, "completion_tokens": 0, "reasoning_tokens": 0, "cost": 0},
        ),
        _scored(True),
        _scored(1.1),
        _scored(float("nan")),
    ],
)
def test_invalid_helper_responses_fail_closed(
    helper: Path, monkeypatch: pytest.MonkeyPatch, response: bytes | dict[str, object]
) -> None:
    _set_response(monkeypatch, response)
    with pytest.raises(CallboardError) as caught:
        screen(_config(helper), None, "sensitive body", (), os.environ)
    assert (caught.value.code, caught.value.extra, str(caught.value)) == (
        "screening_unavailable",
        {"screening_failure": "invalid_response"},
        "screening helper returned invalid data",
    )


def test_missing_helper_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(CallboardError) as caught:
        screen(_config(tmp_path / "missing"), None, "body", (), os.environ)
    assert (caught.value.code, caught.value.extra) == (
        "screening_unavailable",
        {"screening_failure": "helper_unavailable"},
    )


@pytest.mark.parametrize(
    ("exit_code", "reason", "message"),
    [
        (1, "helper_unavailable", "screening helper failed"),
        (65, "invalid_response", "screening provider returned no usable scores"),
        (75, "provider_error", "screening provider could not complete the request"),
        (76, "rate_limited", "screening provider rate limited the request"),
        (
            77,
            "credential_error",
            "screening provider credentials are missing, invalid or inaccessible",
        ),
        (
            78,
            "configuration_error",
            "screening helper or provider rejected the scoring configuration",
        ),
        (124, "timeout", "screening provider timed out"),
    ],
)
def test_helper_exit_reasons_are_explicit(
    helper: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    reason: str,
    message: str,
) -> None:
    monkeypatch.setenv("FAKE_SCREEN_EXIT", str(exit_code))
    monkeypatch.setenv("FAKE_SCREEN_FAILURE_DETAIL", "private helper diagnostic")
    with pytest.raises(CallboardError) as caught:
        screen(_config(helper), None, "body", (), os.environ)
    assert (caught.value.code, caught.value.extra, str(caught.value)) == (
        "screening_unavailable",
        {"screening_failure": reason},
        message,
    )
    assert capsys.readouterr() == ("", "")


def test_wall_clock_deadline_covers_the_helper_process(
    helper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_SCREEN_DELAY", "60")
    started = time.monotonic()
    with pytest.raises(CallboardError) as caught:
        screen(_config(helper, timeout=0.1), None, "body", (), os.environ)
    assert (caught.value.code, caught.value.extra) == (
        "screening_unavailable",
        {"screening_failure": "timeout"},
    )
    assert time.monotonic() - started < 2


def _setup(cb: Callboard, *options: str, mode: str = "llm") -> Result:
    return cb("security", "setup", "--mode", mode, "--model", "test/model", "--json", *options)


def test_setup_discloses_data_and_requires_consent(
    cb: Callboard, helper: Path, tmp_path: Path
) -> None:
    result = _setup(cb, "--helper", str(helper))
    assert result.code == 2
    assert result.json()["error"] == {
        "code": "usage",
        "message": "pass --consent to agree to send message subjects, bodies, attachment filenames,"
        " group descriptions, away notes and deletion reasons to the screening provider",
    }
    assert not config_path(os.environ).exists()
    assert not (tmp_path / "captured.json").exists()


def test_setup_enables_screening_and_preserves_existing_settings(
    cb: Callboard, helper: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_response(monkeypatch, "app_key")
    path = config_path(os.environ)
    path.parent.mkdir(parents=True)
    previous = '# existing config\nmax_attachment_bytes = 123\nping_command = ["custom-bell"]\n'
    path.write_text(previous)
    result = _setup(cb, "--consent", "--helper", str(helper), "--flag-threshold", "0.7")
    assert result.code == 0
    assert result.json()["security"]["credential_source"] == "app_key"
    staged = json.loads((tmp_path / "captured.json").read_bytes())
    assert staged == {"mode": "llm", "credential_ref": result.json()["security"]["credential_ref"]}
    assert path.read_text().startswith(previous)
    config = load_config(path)
    assert config.security.credential_ref == staged["credential_ref"]
    assert (config.max_attachment_bytes, config.ping_command) == (123, ("custom-bell",))
    assert (config.security.enabled, config.security.model, config.security.flag_threshold) == (
        True,
        "test/model",
        0.7,
    )
    assert path.stat().st_mode & 0o777 == 0o600


def test_setup_preserves_the_policy_options_it_did_not_set(
    cb: Callboard, helper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_response(monkeypatch)
    path = config_path(os.environ)
    path.parent.mkdir(parents=True)
    previous = 'ping_command = ["custom-bell"]\n\n'
    path.write_text(
        f"{previous}[security] # retained header comment\n# retained security comment\n"
        'enabled = true # retained inline comment\nmode = "decisions"\nmodel = "test/old-model"\n'
        f'helper = "{helper}"\ntimeout = 1.2\nflag_threshold = 0.4\nreject_threshold = 0.7\n'
        "# retained trailing comment\n"
    )
    result = _setup(cb, "--consent")
    assert result.code == 0
    assert path.read_text().startswith(
        f"{previous}[security] # retained header comment\n# retained security comment\n"
        "# retained inline comment\n# retained trailing comment\n"
    )
    policy = load_config(path).security
    assert (
        policy.model,
        policy.helper,
        policy.timeout,
        policy.flag_threshold,
        policy.reject_threshold,
    ) == (
        "test/model",
        str(helper),
        1.2,
        0.4,
        0.7,
    )


def test_setup_failure_leaves_existing_config_intact(
    cb: Callboard, helper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_response(monkeypatch, "bad")
    path = config_path(os.environ)
    path.parent.mkdir(parents=True)
    previous = "max_attachment_bytes = 123\n"
    path.write_text(previous)
    result = _setup(cb, "--consent", "--helper", str(helper))
    assert result.code == 1
    assert result.json()["error"]["code"] == "screening_unavailable"
    assert path.read_text() == previous


@pytest.mark.parametrize("failure", ["concurrent_edit", "replace_failed", "interrupted"])
def test_failed_setup_preserves_the_active_application_key(
    cb: Callboard, helper: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _setup_response(monkeypatch, "app_key")
    store = tmp_path / "fake-keyring"
    store.mkdir()
    (store / APP_KEY_REF).write_text("active credential")
    monkeypatch.setenv("FAKE_SCREEN_STORE", str(store))
    path = config_path(os.environ)
    path.parent.mkdir(parents=True)
    previous = (
        '[security]\nenabled = true\nmode = "llm"\nmodel = "test/model"\n'
        f'helper = "{helper}"\ncredential_source = "app_key"\ncredential_ref = "{APP_KEY_REF}"\n'
    )
    path.write_text(previous)
    suffix = ""
    if failure == "concurrent_edit":
        monkeypatch.setenv("FAKE_SCREEN_CONFIG_CHANGE", str(path))
        suffix = "# concurrent edit\n"
    else:

        def fail_replace(_source: Path, _target: Path) -> Path:
            if failure == "interrupted":
                raise KeyboardInterrupt
            raise OSError("synthetic replace failure")

        monkeypatch.setattr(Path, "replace", fail_replace)
    result = _setup(cb, "--consent", "--helper", str(helper))
    expected = (130, "interrupted") if failure == "interrupted" else (2, "invalid_config")
    assert (result.code, result.json()["error"]["code"]) == expected
    assert path.read_text() == previous + suffix
    assert (store / APP_KEY_REF).read_text() == "active credential"
    staged = json.loads((tmp_path / "captured.json").read_bytes())
    reference = staged["credential_ref"]
    assert (store / reference).read_text() == "fresh credential"
    digest = sha256(f"callboard-screening:{reference}".encode()).hexdigest()
    assert result.json()["staged_credential"] == {
        "reference": reference,
        "service": f"camlock:{digest}",
        "account": "openrouter",
    }
    assert (
        f"staged key reference {reference}, service camlock:{digest}"
        in result.json()["error"]["message"]
    )
    monkeypatch.delenv("FAKE_SCREEN_CONFIG_CHANGE", raising=False)
    _set_response(monkeypatch, _scored(0.1))
    assert screen(load_config(path), None, "body", (), os.environ).action == "allow"
    assert (store / "selected").read_text() == "active credential"


@pytest.mark.parametrize(
    "old_section", ['"security".enabled = false', "security = {enabled = false}"]
)
def test_setup_preserves_other_config_and_comments_for_dotted_and_inline_security(
    cb: Callboard, helper: Path, monkeypatch: pytest.MonkeyPatch, old_section: str
) -> None:
    _setup_response(monkeypatch)
    path = config_path(os.environ)
    path.parent.mkdir(parents=True)
    prefix = "# root comment\nmax_attachment_bytes   = 123 # inline root comment\n"
    ping = 'ping_command = [\n  "custom-🙂", # bellhop executable\n  "\\u007f",\n]\n'
    path.write_text(f"{prefix}{old_section} # previous security comment\n{ping}")
    result = _setup(cb, "--consent", "--helper", str(helper))
    assert result.code == 0
    assert path.read_text().startswith(f"{prefix}# previous security comment\n{ping}")
    config = load_config(path)
    assert config.ping_command == ("custom-🙂", "\x7f")
    assert config.security.enabled


def test_setup_pins_path_lookup_to_the_executable_checked(
    cb: Callboard, helper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_response(monkeypatch)
    monkeypatch.setenv("PATH", str(helper.parent))
    result = _setup(cb, "--consent", "--helper", helper.name)
    assert result.code == 0
    config = load_config(config_path(os.environ))
    assert config.security.helper == str(helper)
    monkeypatch.setenv("PATH", os.defpath)
    _set_response(monkeypatch, _scored(0.1))
    assert screen(config, None, "body", (), os.environ).action == "allow"


def test_unsupported_mode_leaves_setup_disabled(
    cb: Callboard, helper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_SCREEN_EXIT", "69")
    result = _setup(cb, "--consent", "--helper", str(helper), mode="decisions")
    assert result.code == 1
    assert result.json()["screening_failure"] == "unsupported_mode"
    assert load_config(config_path(os.environ)) == Config()


def _abnormal_setup_command(
    helper: Path, *, deadline_fifo: Path | None = None, suppress_sigint: bool = False
) -> list[str]:
    if suppress_sigint and deadline_fifo is not None:
        raise ValueError("suppress_sigint requires deadline_fifo=None")
    if deadline_fifo is None:
        source = (
            "import sys; from callboard.cli import main; import callboard.security as security; "
            "security.SETUP_TIMEOUT = 60.0; sys.exit(main(sys.argv[1:]))"
        )
    else:
        source = (
            "import os, select, sys, time; from callboard.cli import main; "
            "import callboard.security as security; "
            "security.SETUP_TIMEOUT = 0.2; real_transfer = security._transfer\n"
            "def _gated_transfer(process, request, deadline):\n"
            f"    fd = os.open({str(deadline_fifo)!r}, os.O_RDONLY)\n"
            "    try:\n"
            "        watched = [fd] if process.stdout is None else [fd, process.stdout.fileno()]\n"
            "        ready = select.select(watched, [], [], 15.0)[0]\n"
            "        assert ready\n"
            "        if fd in ready:\n"
            "            os.read(fd, 1)\n"
            "    finally:\n"
            "        os.close(fd)\n"
            "    return real_transfer(process, request, time.monotonic() + security.SETUP_TIMEOUT)\n"
            "security._transfer = _gated_transfer\n"
            "sys.exit(main(sys.argv[1:]))\n"
        )
    command = [
        sys.executable,
        "-c",
        source,
        "security",
        "setup",
        "--mode",
        "llm",
        "--model",
        "test/model",
        "--consent",
        "--helper",
        str(helper),
        "--json",
    ]
    if deadline_fifo is None:
        command = interruptible_command(command)
        if suppress_sigint:
            command = suppressed_sigint_command(command)
    return command


def _abnormal_setup_env(
    control_fifo: Path, alive_fifo: Path, *, ready_delay: float
) -> dict[str, str]:
    env = dict(os.environ)
    env["FAKE_SCREEN_TTY"] = "yes"
    env["FAKE_SCREEN_DELAY"] = "60"
    env["FAKE_SCREEN_CONTROL_FIFO"] = str(control_fifo)
    env["FAKE_SCREEN_ALIVE_FIFO"] = str(alive_fifo)
    if ready_delay:
        env["FAKE_SCREEN_READY_DELAY"] = str(ready_delay)
    else:
        env.pop("FAKE_SCREEN_READY_DELAY", None)
    return env


def _assert_abnormal_setup_restores_terminal(
    helper: Path,
    tmp_path: Path,
    *,
    interrupt: bool,
    ready_delay: float = 0.0,
    suppress_sigint: bool = False,
) -> None:
    control_fifo = tmp_path / "setup-control.fifo"
    alive_fifo = tmp_path / "setup-alive.fifo"
    os.mkfifo(control_fifo)
    os.mkfifo(alive_fifo)
    env = _abnormal_setup_env(control_fifo, alive_fifo, ready_delay=ready_delay)
    deadline_fifo: Path | None = None
    if not interrupt:
        deadline_fifo = tmp_path / "start-deadline.fifo"
        os.mkfifo(deadline_fifo)
    command = _abnormal_setup_command(
        helper, deadline_fifo=deadline_fifo, suppress_sigint=suppress_sigint
    )
    with ExitStack() as stack:
        control_fd = os.open(control_fifo, os.O_RDWR | os.O_NONBLOCK)
        stack.callback(os.close, control_fd)
        stack.callback(control_fifo.unlink, missing_ok=True)
        alive_r = os.open(alive_fifo, os.O_RDONLY | os.O_NONBLOCK)
        stack.callback(os.close, alive_r)
        alive_w: int | None = os.open(alive_fifo, os.O_WRONLY | os.O_NONBLOCK)
        stack.callback(lambda: os.close(alive_w) if alive_w is not None else None)
        deadline_fd: int | None = None
        if deadline_fifo is not None:
            deadline_fd = os.open(deadline_fifo, os.O_RDWR | os.O_NONBLOCK)
            stack.callback(os.close, deadline_fd)
        master, slave = pty.openpty()
        stack.callback(os.close, master)
        stack.callback(os.close, slave)
        original = termios.tcgetattr(slave)
        with session_process(command, stdin=slave, env=env) as call:
            assert call.stderr is not None
            line = read_line_before_exit(call.stderr.fileno(), call, timeout=15.0)
            if line != b"echo masked\n":
                out, err = call.communicate(timeout=2) if call.poll() is not None else (b"", b"")
                raise AssertionError(
                    f"setup helper did not mask echo: line={line!r} code={call.returncode}"
                    f" out={out!r} err={err!r}"
                )
            assert read_line_before_exit(alive_r, call, timeout=5.0) == b"1\n"
            if alive_w is not None:
                os.close(alive_w)
                alive_w = None
            assert call.poll() is None
            assert select.select([alive_r], [], [], 0)[0] == []
            assert termios.tcgetattr(slave)[3] & termios.ECHO == 0
            os.write(master, b"pending-test-input")
            triggered = time.monotonic()
            if interrupt:
                call.send_signal(signal.SIGINT)
            else:
                assert deadline_fd is not None
                os.write(deadline_fd, b"g")
            output, error = call.communicate(timeout=10)
            elapsed = time.monotonic() - triggered
        assert elapsed < 3
        assert error == b""
        assert wait_for_eof(alive_r, timeout=2.0)
        assert termios.tcgetattr(slave) == original
        os.write(master, b"next reader\n")
        assert select.select([slave], [], [], 1)[0] == [slave]
        assert os.read(slave, 100) == b"next reader\n"
        report = json.loads(output)
        if interrupt:
            assert (call.returncode, report["error"]["code"]) == (130, "interrupted")
        else:
            assert (call.returncode, report["screening_failure"]) == (1, "timeout")


@pytest.mark.parametrize("interrupt", [False, True], ids=["deadline", "keyboard"])
def test_abnormal_setup_restores_terminal_echo_and_discards_input(
    helper: Path, tmp_path: Path, interrupt: bool
) -> None:
    _assert_abnormal_setup_restores_terminal(helper, tmp_path, interrupt=interrupt)


def test_abnormal_setup_deadline_handles_slow_readiness(helper: Path, tmp_path: Path) -> None:
    _assert_abnormal_setup_restores_terminal(helper, tmp_path, interrupt=False, ready_delay=0.25)


def test_abnormal_setup_keyboard_handles_slow_readiness_and_suppressed_sigint(
    helper: Path, tmp_path: Path
) -> None:
    _assert_abnormal_setup_restores_terminal(
        helper, tmp_path, interrupt=True, ready_delay=0.15, suppress_sigint=True
    )
