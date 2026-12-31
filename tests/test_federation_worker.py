import base64
import grp
import json
import os
import plistlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from callboard.bellhop_client import BellhopNotStarted, Caller, Reply, call
from callboard.cli import federation as cli
from callboard.cli import main
from callboard.cli.dispatch import run
from callboard.config import Peer
from callboard.deletion import delete_message
from callboard.federation import receive_direct
from callboard.federation_wire import DELIVER_DM, READ_ACK, TIMESTAMP, accepted, decode_direct
from callboard.models import STAMP, Away, Notification, Runtime
from callboard.paths import config_path, store_path
from callboard.receipts import mark_read
from callboard.store import durable_write, open_store, pin_machine, set_away
from callboard.transport import DIRECTORY, EXCHANGE_SECONDS, ExchangeError, Request
from callboard.trusted_paths import FEDERATION_PATH
from helpers import CLOCK, Callboard, FakeBellhop, fake_path_owner, rows, seed

SOURCE = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture(autouse=True)
def _isolated_bellhop_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BELLHOP_RUNTIME_DIR", raising=False)


@pytest.fixture
def renderer_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    python = tmp_path.resolve() / "renderer-python"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python.chmod(0o700)
    monkeypatch.setattr(sys, "_base_executable", str(python), raising=False)
    return python


def _executable(path: Path) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _set_config(text: str = '[federation]\nmachine = "laptop"\n') -> Path:
    path = config_path(os.environ)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _peer_config(name: str, root: Path, address: str = "127.0.0.1") -> str:
    identity, pin = root / f"{name}.key", root / f"{name}.pins"
    for path in (identity, pin):
        path.touch(mode=0o600)
    return (
        f"\n[federation.peers.{name}]\n"
        f'user = "tester"\naddresses = ["{address}"]\nport = 22\n'
        f"identity_file = {json.dumps(str(identity))}\nknown_hosts_file = {json.dumps(str(pin))}\n"
    )


@pytest.mark.usefixtures("renderer_python")
def test_launch_agent_uses_explicit_paths_and_a_clean_environment(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve() / "user $ dollar & space"
    root.mkdir()
    for key, name in (("HOME", "home"), ("XDG_DATA_HOME", "data"), ("XDG_CONFIG_HOME", "conf")):
        monkeypatch.setenv(key, str(root / name))
    monkeypatch.setenv("CALLBOARD_AS", "inherited-agent")
    monkeypatch.setenv("PYTHONPATH", "/untrusted/path")
    monkeypatch.setenv("FAKE_BELLHOP_LOG", "/should/not/enter/service")
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(root / "Pi socket dir"))
    program = _executable(root / "installed callboard")
    bellhop = _executable(root / "installed bellhop")
    helpers = root / "helper programs"
    helpers.mkdir()
    alias = root / "callboard symlink"
    alias.symlink_to(program)
    config = _set_config()
    result = cb(
        "federation",
        "service",
        "launchd",
        "--program",
        str(alias),
        "--bellhop",
        str(bellhop),
        "--bin-dir",
        str(helpers),
    )
    assert result.code == 0, result.err
    service = plistlib.loads(result.out.encode())
    assert service["WorkingDirectory"] == "/"
    assert service["KeepAlive"] and service["ThrottleInterval"] == 5
    assert service["Umask"] == 0o077
    environment = [
        "/usr/bin/env",
        "-i",
        f"HOME={root / 'home'}",
        f"PATH={root}:{helpers}:/usr/bin:/bin",
        f"XDG_CONFIG_HOME={root / 'conf'}",
        f"XDG_DATA_HOME={root / 'data'}",
        f"XDG_STATE_HOME={os.environ['XDG_STATE_HOME']}",
        f"BELLHOP_RUNTIME_DIR={root / 'Pi socket dir'}",
    ]
    arguments = service["ProgramArguments"]
    assert arguments[: len(environment)] == environment
    launcher = arguments[len(environment) :]
    assert launcher[0] == str(tmp_path.resolve() / "renderer-python")
    assert launcher[1:4] == ["-I", "-S", "-c"]
    assert launcher[5:] == [
        str(config),
        str(alias),
        "federation",
        "worker",
        "--config",
        str(config),
        "--store",
        str(store_path(os.environ)),
        "--bellhop",
        str(bellhop),
        "--syslog",
    ]
    plutil = shutil.which("plutil")
    if plutil:
        path = root / "io.github.nielsmadan.callboard.federation.plist"
        path.write_text(result.out, encoding="utf-8")
        subprocess.run([plutil, "-lint", str(path)], capture_output=True, check=True, timeout=5)


@pytest.mark.usefixtures("renderer_python")
def test_systemd_unit_preserves_path_metacharacters(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _executable(tmp_path.resolve() / 'installed "$name" %worker')
    bellhop = _executable(tmp_path.resolve() / "installed bellhop")
    config = _set_config().resolve()
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(tmp_path / 'Pi "$path" %socket'))
    result = cb(
        "federation", "service", "systemd", "--program", str(program), "--bellhop", str(bellhop)
    )
    assert result.code == 0, result.err
    assert 'ExecStart=:/usr/bin/env "-i" ' in result.out
    assert 'installed \\"$name\\" %%worker"' in result.out
    assert 'Pi \\"$path\\" %%socket"' in result.out
    assert f'"--config" "{config_path(os.environ)}"' in result.out
    assert f'"--store" "{store_path(os.environ)}"' in result.out
    assert '"--bellhop" "' + str(bellhop) + '"' in result.out
    assert "Restart=always\nRestartSec=5s\n" in result.out
    assert "WorkingDirectory=/\nUMask=0077\n" in result.out
    assert config.is_file()
    analyze = shutil.which("systemd-analyze")
    if analyze:
        path = tmp_path / "callboard-federation.service"
        path.write_text(result.out, encoding="utf-8")
        subprocess.run([analyze, "verify", str(path)], capture_output=True, check=True, timeout=8)


@pytest.mark.parametrize("value", ["relative", "/local/parent/../child", "/local/line\nbreak"])
def test_service_rejects_an_invalid_bellhop_runtime_directory(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    root = tmp_path.resolve()
    _set_config()
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", value)
    result = cb(
        "federation",
        "service",
        "launchd",
        "--program",
        str(_executable(root / "callboard")),
        "--bellhop",
        str(_executable(root / "bellhop")),
    )
    assert (result.code, result.out, result.err) == (
        1,
        "",
        "callboard: a canonical absolute path without control characters is required\n",
    )


@pytest.mark.usefixtures("renderer_python")
def test_authorized_key_renderer_binds_peer_and_ignores_public_key_comment(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve() / '''local $HOME's "install"'''
    root.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(root / "private db"))
    program = _executable(root / "callboard")
    _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", root))
    raw = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
    key = base64.b64encode(raw).decode()
    public = root / "studio.pub"
    public.write_text(f'ssh-ed25519 {key} ",command="unexpected"\n', encoding="utf-8")
    args = ("federation", "authorized-key", "studio", "--program", str(program), "--public-key")
    result = cb(*args, str(public))
    assert result.code == 0, result.err
    assert result.out.startswith('restrict,command="exec /usr/bin/env -i PATH=/usr/bin:/bin ')
    assert " federation receive studio --config " in result.out
    assert result.out.endswith(f'" ssh-ed25519 {key} callboard-studio\n')
    assert len(result.out.splitlines()) == 1
    public.write_text(f"restrict ssh-ed25519 {key}\n", encoding="utf-8")
    assert cb(*args, str(public)).err.endswith("expected an ssh-ed25519 public key\n")
    valid = cb(*args[:2], "missing", *args[3:], str(public))
    assert (valid.code, valid.err) == (3, "callboard: unknown federation peer\n")
    invalid = cb(*args[:2], "other/missing", *args[3:], str(public))
    assert (invalid.code, invalid.err) == (2, "callboard: invalid federation peer name\n")


@pytest.mark.skipif(sys.platform != "darwin", reason="requires the macOS admin group")
@pytest.mark.usefixtures("renderer_python")
def test_homebrew_install_renders_services_keys_and_starts_worker(
    cb: Callboard, tmp_path: Path
) -> None:
    admin = grp.getgrnam("admin").gr_gid
    if admin not in os.getgroups():
        pytest.skip("requires membership in the macOS admin group")
    root = tmp_path.resolve()
    bins, cellar, helpers = (root / name for name in ("bin", "Cellar", "helpers"))
    for directory in (bins, cellar, helpers):
        directory.mkdir()
        os.chown(directory, -1, admin)
        directory.chmod(0o775)
    installed = {name: _executable(cellar / name) for name in ("callboard", "bellhop")}
    for name, executable in installed.items():
        os.chown(executable, -1, admin)
        executable.chmod(0o775)
        (bins / name).symlink_to(executable)
    config = _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", root))
    program_args = ("--program", str(bins / "callboard"))
    result = cb(
        "federation",
        "service",
        "launchd",
        *program_args,
        "--bellhop",
        str(bins / "bellhop"),
        "--bin-dir",
        str(helpers),
    )
    assert result.code == 0, result.err
    arguments = plistlib.loads(result.out.encode())["ProgramArguments"]
    assert f"PATH={bins}:{helpers}:/usr/bin:/bin" in arguments
    assert str(bins / "callboard") in arguments
    assert arguments[arguments.index("--bellhop") + 1] == str(bins / "bellhop")

    public = root / "studio.pub"
    raw = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
    public.write_text(f"ssh-ed25519 {base64.b64encode(raw).decode()}\n", encoding="utf-8")
    result = cb(
        "federation", "authorized-key", "studio", *program_args, "--public-key", str(public)
    )
    assert result.code == 0, result.err
    assert f"{bins / 'callboard'} federation receive studio" in result.out

    _set_config()
    store = store_path(os.environ).resolve()
    with _worker_process(_worker_args(config, store, bins / "bellhop"), root / "worker.log"):
        assert store.is_file()

    config.chmod(0o660)
    os.chown(config, -1, admin)
    refusal = _worker_result(_worker_args(config, store, bins / "bellhop"))
    assert refusal.returncode == 2
    assert "untrusted file 'config.toml'" in refusal.stderr


def test_service_rejects_writable_executables_and_helper_directories(
    cb: Callboard, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    _set_config()
    program = _executable(root / "callboard")
    bellhop = _executable(root / "bellhop")
    helpers = root / "helpers"
    helpers.mkdir()
    args = (
        "federation",
        "service",
        "systemd",
        "--program",
        str(program),
        "--bellhop",
        str(bellhop),
        "--bin-dir",
        str(helpers),
    )
    bellhop.chmod(0o777)
    assert "untrusted file 'bellhop'" in cb(*args).err
    bellhop.chmod(0o700)
    helpers.chmod(0o1777)
    assert "untrusted directory component 'helpers'" in cb(*args).err
    helpers.chmod(0o775)
    assert "untrusted directory component 'helpers'" in cb(*args).err


def test_service_rejects_untrusted_interpreter(
    cb: Callboard, tmp_path: Path, renderer_python: Path
) -> None:
    root = tmp_path.resolve()
    _set_config()
    renderer_python.chmod(0o777)
    result = cb(
        "federation",
        "service",
        "launchd",
        "--program",
        str(_executable(root / "callboard")),
        "--bellhop",
        str(_executable(root / "bellhop")),
    )
    assert result.code == 2
    assert "untrusted file 'renderer-python'" in result.err


@pytest.mark.usefixtures("renderer_python")
def test_trusted_installer_renders_service_and_key_and_starts_worker(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    bins, release, helpers = (root / name for name in ("bin", "release", "helpers"))
    for directory in (bins, release, helpers):
        directory.mkdir(mode=0o755)
    program = _executable(release / "callboard")
    bellhop = _executable(release / "bellhop")
    program_link, bellhop_link = bins / "callboard", bins / "bellhop"
    program_link.symlink_to(program)
    bellhop_link.symlink_to(bellhop)
    uid = os.geteuid() + 1
    fake_path_owner(
        monkeypatch, uid, bins, release, helpers, program, bellhop, program_link, bellhop_link
    )
    accounts = {"deploy": SimpleNamespace(pw_uid=uid)}
    monkeypatch.setattr("callboard.trusted_paths.pwd.getpwnam", accounts.__getitem__)
    config = _set_config(
        '[federation]\nmachine = "laptop"\ntrusted_install_users = ["deploy"]\n'
        + _peer_config("studio", root)
    )
    program_args = ("--program", str(program_link))
    result = cb(
        "federation",
        "service",
        "launchd",
        *program_args,
        "--bellhop",
        str(bellhop_link),
        "--bin-dir",
        str(helpers),
    )
    assert result.code == 0, result.err
    args = plistlib.loads(result.out.encode())["ProgramArguments"]
    assert args[args.index("federation") - 1] == str(program_link)
    assert args[args.index("--bellhop") + 1] == str(bellhop_link)
    assert f"PATH={bins}:{helpers}:/usr/bin:/bin" in args

    public = root / "studio.pub"
    raw = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
    public.write_text(f"ssh-ed25519 {base64.b64encode(raw).decode()}\n", encoding="utf-8")
    result = cb(
        "federation", "authorized-key", "studio", *program_args, "--public-key", str(public)
    )
    assert result.code == 0, result.err
    assert f"{program_link} federation receive studio" in result.out

    worker_binaries: list[Path] = []
    monkeypatch.setattr(
        cli, "_worker_loop", lambda paths, *_: worker_binaries.append(paths.bellhop)
    )
    store = store_path(os.environ).resolve()
    result = cb(*_worker_args(config, store, bellhop_link))
    assert result.code == 0, result.err
    assert worker_binaries == [bellhop_link]


def _rendered_launch(
    cb: Callboard, manager: str, root: Path, program: Path, bellhop: Path
) -> list[str]:
    if manager == "ssh":
        raw = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
        public = root / "studio.pub"
        public.write_text(f"ssh-ed25519 {base64.b64encode(raw).decode()}\n")
        rendered = cb(
            "federation",
            "authorized-key",
            "studio",
            "--program",
            str(program),
            "--public-key",
            str(public),
        )
        assert rendered.code == 0, rendered.err
        command, _ = json.JSONDecoder().raw_decode(rendered.out.removeprefix("restrict,command="))
        assert isinstance(command, str)
        assert str(program) in shlex.split(command)
        return ["/bin/sh", "-c", command]
    rendered = cb(
        "federation",
        "service",
        manager,
        "--program",
        str(program),
        "--bellhop",
        str(bellhop),
        "--bin-dir",
        str(root / "helpers"),
    )
    assert rendered.code == 0, rendered.err
    if manager == "launchd":
        command = plistlib.loads(rendered.out.encode())["ProgramArguments"]
    else:
        (start,) = [line for line in rendered.out.splitlines() if line.startswith("ExecStart=")]
        command = shlex.split(start.removeprefix("ExecStart=:").replace("%%", "%"))
    assert command[command.index("federation") - 1] == str(program)
    assert command[command.index("--bellhop") + 1] == str(bellhop)
    assert f"PATH={program.parent}:{root / 'helpers'}:/usr/bin:/bin" in command
    return list(command)


@pytest.mark.parametrize("manager", ["ssh", "launchd", "systemd"])
@pytest.mark.usefixtures("renderer_python")
def test_rendered_launch_checks_current_symlink_target(
    cb: Callboard, tmp_path: Path, manager: str
) -> None:
    root = tmp_path.resolve()
    bins = root / "bin"
    bins.mkdir()
    for version in ("first", "second"):
        release_bin = root / version / "bin"
        release_bin.mkdir(parents=True)
        _executable(release_bin / "callboard").write_text(
            f"#!/bin/sh\nprintf '%s\\n' {version} \"$PATH\"\n"
        )
        _executable(release_bin / "bellhop")
    current = root / "current"
    current.symlink_to("first")
    (root / "helpers").symlink_to("current/bin")
    program, bellhop = bins / "callboard", bins / "bellhop"
    program.symlink_to("../current/bin/callboard")
    bellhop.symlink_to("../current/bin/bellhop")
    _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", root))
    command = _rendered_launch(cb, manager, root, program, bellhop)

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            env={**os.environ, "SSH_ORIGINAL_COMMAND": "callboard-federation-v1"},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    first = run()
    assert first.returncode == 0, first.stderr
    assert first.stdout.splitlines()[0] == "first"
    current.unlink()
    current.symlink_to("second")
    updated = run()
    assert updated.returncode == 0, updated.stderr
    version, path = updated.stdout.splitlines()
    assert version == "second"
    if manager != "ssh":
        assert str(root / "second" / "bin") in path.split(os.pathsep)

    (root / "second" / "bin" / "callboard").chmod(0o777)
    refused = run()
    assert (refused.returncode, refused.stdout) == (1, "")
    assert "untrusted file 'callboard'" in refused.stderr


def test_running_worker_rechecks_bellhop_link_before_notifications(
    cb: Callboard,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path.resolve()
    versions = [root / name for name in ("first", "second")]
    for version in versions:
        version.mkdir()
        payload = json.dumps({"schema_version": 1, "version": version.name})
        _executable(version / "bellhop").write_text(f"#!/bin/sh\nprintf '%s\\n' '{payload}'\n")
    current = root / "current"
    current.symlink_to(versions[0])
    monkeypatch.setenv(FEDERATION_PATH, str(current))
    config = _set_config()
    seen: list[tuple[object, str]] = []
    now = 100.0

    def notify(
        _conn: object, _config: object, caller: Caller, _now: str, **_kw: object
    ) -> tuple[int, list[str]]:
        payload = call(caller, ("version",)).payload
        seen.append((payload["version"], caller.env["PATH"]))
        if len(seen) == 1:
            current.unlink()
            current.symlink_to(versions[1])
        else:
            (versions[1] / "bellhop").chmod(0o777)
        return 0, []

    def advance(seconds: float) -> None:
        nonlocal now
        if now >= 104:
            raise KeyboardInterrupt
        now += seconds

    monkeypatch.setattr(cli, "ring_remote_messages", notify)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    with pytest.raises(KeyboardInterrupt):
        cb(*_worker_args(config, store_path(os.environ).resolve(), current / "bellhop"))
    assert seen == [(version.name, str(version)) for version in versions]
    assert "untrusted file 'bellhop'" in capsys.readouterr().err


def _worker_args(config: Path, store: Path, bellhop: Path) -> list[str]:
    return [
        "federation",
        "worker",
        "--config",
        str(config),
        "--store",
        str(store),
        "--bellhop",
        str(bellhop),
    ]


def _worker_result(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "callboard", *args],
        env={**os.environ, "PYTHONPATH": str(SOURCE)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


@contextmanager
def _worker_process(args: list[str], log: Path) -> Iterator[subprocess.Popen[bytes]]:
    with (
        log.open("wb") as output,
        subprocess.Popen(
            [sys.executable, "-m", "callboard", *args],
            env={**os.environ, "PYTHONPATH": str(SOURCE)},
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as process,
    ):
        ready = False
        try:
            deadline = time.monotonic() + 5
            while process.poll() is None and time.monotonic() < deadline:
                if "worker started" in log.read_text(encoding="utf-8"):
                    ready = True
                    break
                time.sleep(0.02)
            else:
                pytest.fail(
                    f"worker did not start (status {process.poll()})\n"
                    f"{log.read_text(encoding='utf-8')}"
                )
            yield process
        finally:
            status = process.poll()
            if status is None:
                process.terminate()
                try:
                    status = process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    raise
                assert status == 0, f"worker stopped with status {status}\n{log.read_text('utf-8')}"
            elif ready:
                pytest.fail(
                    f"worker exited before teardown (status {status})\n"
                    f"{log.read_text(encoding='utf-8')}"
                )


def test_one_worker_per_store_and_a_clean_restart(tmp_path: Path) -> None:
    config, store = _set_config().resolve(), store_path(os.environ).resolve()
    args = _worker_args(config, store, _executable(tmp_path.resolve() / "bellhop"))
    with _worker_process(args, tmp_path / "first.log"):
        duplicate = _worker_result(args)
        assert duplicate.returncode == 1
        assert re.fullmatch(
            rf"callboard: {TIMESTAMP.pattern} a federation worker already holds this store\n",
            duplicate.stderr,
        )
    with _worker_process(args, tmp_path / "second.log"):
        assert store.is_file()


def test_worker_fixture_reports_a_premature_exit_after_readiness(tmp_path: Path) -> None:
    config, store = _set_config().resolve(), store_path(os.environ).resolve()
    args = _worker_args(config, store, _executable(tmp_path.resolve() / "bellhop"))
    with (
        pytest.raises(
            pytest.fail.Exception,
            match=r"worker exited before teardown \(status 0\)\n"
            rf"callboard: {TIMESTAMP.pattern} federation worker started",
        ),
        _worker_process(args, tmp_path / "worker.log") as process,
    ):
        process.terminate()
        assert process.wait(timeout=5) == 0


def test_worker_refuses_a_symlink_lock_and_keeps_its_target(tmp_path: Path) -> None:
    config, store = _set_config().resolve(), store_path(os.environ).resolve()
    store.parent.mkdir(mode=0o700, parents=True)
    target = tmp_path / "other"
    target.write_text("keep", encoding="utf-8")
    store.with_name(store.name + ".worker").symlink_to(target)
    failed = _worker_result(
        _worker_args(config, store, _executable(tmp_path.resolve() / "bellhop"))
    )
    assert failed.returncode == 1
    assert "cannot open federation lock callboard.sqlite.worker" in failed.stderr
    assert target.read_text(encoding="utf-8") == "keep"


def test_worker_backs_off_per_peer_and_uses_current_configuration(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    initial = '[federation]\nmachine = "laptop"\n' + _peer_config("studio", root)
    config = _set_config(initial + _peer_config("shed", root))
    store = store_path(os.environ).resolve()
    now = 100.0
    attempts: list[tuple[str, float, str]] = []

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds
        if now >= 105:
            raise KeyboardInterrupt

    def exchange(
        peer: Peer,
        machine: str,
        operation: str,
        payload: Mapping[str, object],
        *,
        timeout: float,
        **_options: object,
    ) -> dict[str, object]:
        assert (machine, operation, payload) == ("laptop", DIRECTORY, {})
        assert 0 < timeout <= EXCHANGE_SECONDS
        attempts.append((peer.name, now, peer.addresses[0]))
        if peer.name == "shed":
            raise ExchangeError("dial", "unreachable")
        if peer.addresses == ("127.0.0.1",):
            config.write_text(
                '[federation]\nmachine = "laptop"\n'
                + _peer_config("shed", root)
                + _peer_config("studio", root, "127.0.0.2"),
                encoding="utf-8",
            )
        return {"roster": [{"handle": "alex", "kind": "human"}]}

    monkeypatch.setattr(cli, "exchange", exchange)
    monkeypatch.setattr(
        cli, "time", type("Clock", (), {"monotonic": lambda: now, "sleep": advance})
    )
    with pytest.raises(KeyboardInterrupt):
        cb(*_worker_args(config.resolve(), store, _executable(root / "bellhop")))
    assert attempts == [
        ("shed", 100, "127.0.0.1"),
        ("studio", 100, "127.0.0.1"),
        ("studio", 100, "127.0.0.2"),
        ("shed", 104, "127.0.0.1"),
    ]


@pytest.mark.parametrize("command", ["worker", "sync"])
def test_outbox_rechecks_revoked_peer_between_queued_messages(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    root = tmp_path.resolve()
    machine = '[federation]\nmachine = "laptop"\n'
    config = _set_config(machine + _peer_config("studio", root))
    store = store_path(os.environ).resolve()
    messages: list[object] = []

    def exchange(
        peer: Peer,
        local: str,
        operation: str,
        payload: Mapping[str, object],
        **_options: object,
    ) -> dict[str, object]:
        assert (peer.name, local) == ("studio", "laptop")
        if operation == DIRECTORY:
            return {"roster": [{"handle": "alex", "kind": "human"}]}
        assert operation == DELIVER_DM
        messages.append(payload["body"])
        config.write_text(machine, encoding="utf-8")
        return accepted(Request(operation, dict(payload)))

    def stop(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "exchange", exchange)
    monkeypatch.setattr(
        cli, "time", type("Clock", (), {"monotonic": time.monotonic, "sleep": stop})
    )
    assert cb("join", "alex", "--human").code == 0
    assert cb("federation", "sync", "studio").code == 0
    ids = [
        cb("--as", "alex", "dm", "studio/alex", body, "--json").json()["message"]["id"]
        for body in ("first", "second")
    ]
    if command == "worker":
        with pytest.raises(KeyboardInterrupt):
            cb(*_worker_args(config.resolve(), store, _executable(root / "bellhop")))
    else:
        result = cb("federation", "sync", "studio", "--json")
        assert result.code == 1
        assert result.json()["peers"][0]["outbox"] == {
            "completed": 1,
            "failed": 0,
            "queued": 1,
            "error": {
                "kind": "protocol",
                "code": "protocol",
                "message": "peer configuration changed",
            },
        }
    assert messages == ["first"]
    assert [
        cb("--as", "alex", "receipts", message, "--json").json()["receipts"][0]["delivery"]["state"]
        for message in ids
    ] == ["received", "queued"]


def _receive_messages(store: Path, recipient: str, count: int, *, ping: Notification) -> None:
    with closing(open_store(store)) as conn:
        pin_machine(conn, "laptop")
        for index in range(1, count + 1):
            direct = decode_direct(
                {
                    "origin": {"machine": "studio", "id": f"{index:032x}"},
                    "sender": "studio/alex",
                    "recipient": f"laptop/{recipient}",
                    "sender_kind": "human",
                    "body": "notify the local recipient",
                    "parent": None,
                    "created_at": CLOCK,
                    "ping": ping,
                },
                "studio",
                "laptop",
            )
            receive_direct(conn, direct, f"cb_{index + 0xF00000000000:012x}")


@pytest.mark.parametrize("command", ["worker", "sync", "doctor"])
@pytest.mark.parametrize("change", ["revoked", "downgraded", "invalid"])
def test_rechecks_peer_policy_when_submitting_queued_notices(
    cb: Callboard,
    bellhop: FakeBellhop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    command: str,
) -> None:
    root = tmp_path.resolve()
    machine = '[federation]\nmachine = "laptop"\n'
    peer = _peer_config("studio", root)
    config = _set_config(machine + peer + "allow_wake = true\nallow_interrupt = true\n")
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    _receive_messages(store, "sam", 2, ping="now")
    submissions: list[tuple[str, bool]] = []

    def send(_caller: Caller, args: Sequence[str], **_kwargs: object) -> Reply:
        submissions.append((args[args.index("--urgency") + 1], "--wake" in args))
        if len(submissions) == 1:
            contents = {"revoked": machine, "downgraded": machine + peer, "invalid": "["}[change]
            config.write_text(contents, encoding="utf-8")
        return Reply(
            0, {"status": "ok", "message": {"id": f"bh_{len(submissions):012x}", "state": "sent"}}
        )

    def stop(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    monkeypatch.setattr(cli, "exchange", lambda *args, **kwargs: {"roster": []})
    monkeypatch.setattr(
        cli, "time", type("Clock", (), {"monotonic": time.monotonic, "sleep": stop})
    )
    if command == "worker":
        with pytest.raises(KeyboardInterrupt):
            cb(*_worker_args(config, store, _executable(root / "bellhop")))
    elif command == "sync":
        result = cb("federation", "sync", "--json")
        assert result.json()["notifications"] == (2 if change == "downgraded" else 1)
    else:
        result = cb("doctor", "--reping", "--json")
        assert result.json()["repinged"] == (2 if change == "downgraded" else 1)
    second = ("idle", "sent", 0) if change == "downgraded" else ("now", "pending", 0)
    assert rows(
        "SELECT ping, ping_state, remote_ring_deferrals FROM receipts ORDER BY message_id"
    ) == [
        ("now", "sent", 0),
        second,
    ]
    assert submissions == (
        [("now", True), ("idle", False)] if change == "downgraded" else [("now", True)]
    )


@pytest.mark.parametrize("change", ["route", "read"])
def test_notice_checks_current_route_and_unread_state_before_submission(
    cb: Callboard,
    bellhop: FakeBellhop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", tmp_path.resolve()))
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    _receive_messages(store, "sam", 2, ping="now")
    routes: list[str] = []

    def send(_caller: Caller, args: Sequence[str], **_kwargs: object) -> Reply:
        routes.append(args[1])
        if len(routes) == 1:
            if change == "route":
                seed(("sam", "beta"), replace_route="alpha")
            else:
                with closing(open_store(store)) as other, durable_write(other):
                    mark_read(other, ["cb_f00000000002"], "sam", CLOCK)
        return Reply(
            0, {"status": "ok", "message": {"id": f"bh_{len(routes):012x}", "state": "sent"}}
        )

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    result = cb("doctor", "--reping", "--json")
    if change == "route":
        assert result.json()["repinged"] == 2
        assert routes == ["alpha", "beta"]
    else:
        assert result.json()["repinged"] == 1
        assert routes == ["alpha"]
        assert rows("SELECT read_at, ping_state FROM receipts ORDER BY message_id") == [
            (None, "sent"),
            (CLOCK, "pending"),
        ]


def _seed_outbox(
    cb: Callboard,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    messages: Mapping[str, int],
    *,
    receipts: int,
) -> tuple[Path, Path]:
    config = _set_config(
        '[federation]\nmachine = "laptop"\n'
        + "".join(_peer_config(peer, root) for peer in messages)
    )
    store = store_path(os.environ).resolve()
    seed(("alex", None))

    def directory(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {"roster": [{"handle": "alex", "kind": "human"}]}

    monkeypatch.setattr(cli, "exchange", directory)
    assert cb("federation", "sync").code == 0
    _receive_messages(store, "alex", receipts, ping="none")
    assert cb("--as", "alex", "read", "@studio/alex").code == 0
    for peer, count in messages.items():
        for index in range(count):
            assert cb("--as", "alex", "dm", f"{peer}/alex", f"{peer}-{index}").code == 0
    return config, store


def _stop_at_idle(_seconds: float) -> None:
    raise KeyboardInterrupt


def test_worker_serves_messages_and_other_peers_during_a_bulk_read(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    config, store = _seed_outbox(cb, root, monkeypatch, {"studio": 7, "shed": 7}, receipts=40)
    work: list[tuple[str, str, object]] = []

    def exchange(
        peer: Peer,
        _machine: str,
        operation: str,
        payload: Mapping[str, object],
        *,
        now: Callable[[], float],
        timeout: float,
    ) -> dict[str, object]:
        assert now() == 100.0 and timeout == EXCHANGE_SECONDS
        if operation == DIRECTORY:
            return {"roster": [{"handle": "alex", "kind": "human"}]}
        work.append((peer.name, operation, payload.get("body")))
        return accepted(Request(operation, dict(payload)))

    monkeypatch.setattr(cli, "exchange", exchange)
    monkeypatch.setattr(
        cli, "time", type("Clock", (), {"monotonic": lambda: 100.0, "sleep": _stop_at_idle})
    )
    with pytest.raises(KeyboardInterrupt):
        cb(*_worker_args(config, store, _executable(root / "bellhop")))
    studios = [entry for entry in work if entry[0] == "studio"]
    assert studios[:4] == [
        ("studio", DELIVER_DM, "studio-0"),
        ("studio", READ_ACK, None),
        ("studio", DELIVER_DM, "studio-1"),
        ("studio", READ_ACK, None),
    ]
    assert work.index(("studio", DELIVER_DM, "studio-0")) < work.index(
        ("shed", DELIVER_DM, "shed-6")
    )
    assert len(work) == 54
    assert rows("SELECT state, count(*) FROM federation_deliveries GROUP BY state") == [
        ("received", 14)
    ]


def test_slow_directory_refusals_leave_fair_full_turns_for_outbox_work(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    config, store = _seed_outbox(cb, root, monkeypatch, {"studio": 2}, receipts=1)
    instant = 100.0
    attempts: list[tuple[str, float]] = []

    def exchange(
        _peer: Peer,
        _machine: str,
        operation: str,
        payload: Mapping[str, object],
        *,
        now: Callable[[], float],
        timeout: float,
    ) -> dict[str, object]:
        nonlocal instant
        assert now() == instant
        assert timeout >= 10.0
        attempts.append((operation, instant))
        instant += 10.0
        if operation == DIRECTORY:
            raise ExchangeError("temporary", "directory temporarily unavailable", code="busy")
        return accepted(Request(operation, dict(payload)))

    monkeypatch.setattr(cli, "exchange", exchange)
    monkeypatch.setattr(
        cli, "time", type("Clock", (), {"monotonic": lambda: instant, "sleep": _stop_at_idle})
    )
    with pytest.raises(KeyboardInterrupt):
        cb(*_worker_args(config, store, _executable(root / "bellhop")))
    assert attempts == [
        (DIRECTORY, 100),
        (DELIVER_DM, 110),
        (DIRECTORY, 120),
        (READ_ACK, 130),
        (DIRECTORY, 140),
        (DELIVER_DM, 150),
    ]
    assert rows("SELECT state, count(*) FROM federation_deliveries GROUP BY state") == [
        ("received", 2)
    ]


@pytest.mark.parametrize("command", ["worker", "sync"])
def test_a_notice_left_unsent_by_another_process_is_sent(
    cb: Callboard,
    bellhop: FakeBellhop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    root = tmp_path.resolve()
    config = _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", root))
    store = store_path(os.environ).resolve()
    seed(("lead", None), ("sam", "alpha"))
    bellhop.replay("send", "send-pending.json")
    sent = cb("--as", "lead", "dm", "sam", "synthetic canary", "--json").json()["message"]["id"]
    with closing(open_store(store)) as conn:
        delete_message(conn, sent, "by mistake", CLOCK, sender=None)
        conn.execute("UPDATE receipts SET ping_state = 'confirmed'")
    submissions: list[Sequence[str]] = []

    def send(_caller: Caller, args: Sequence[str], **_kwargs: object) -> Reply:
        submissions.append(args)
        return Reply(0, {"status": "ok", "message": {"id": "bh_00000000000a", "state": "sent"}})

    ticks = iter(range(3))

    def stop(_seconds: float) -> None:
        if next(ticks, None) is None:
            raise KeyboardInterrupt

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr(cli, "exchange", lambda *args, **kwargs: {"roster": []})
    monkeypatch.setattr(
        cli, "time", type("Clock", (), {"monotonic": time.monotonic, "sleep": stop})
    )
    if command == "worker":
        with pytest.raises(KeyboardInterrupt):
            cb(*_worker_args(config, store, _executable(root / "bellhop")))
    else:
        assert cb("federation", "sync").code == 0
    (notice,) = submissions
    assert notice[notice.index("--key") + 1] == f"delete:{sent}:sam"
    assert "--wake" not in notice
    assert rows("SELECT notice FROM deletion_recipients WHERE recipient = 'sam'") == [("stored",)]


def _seed_pending_deletion(
    cb: Callboard,
    bellhop: FakeBellhop,
    store: Path,
    recipients: Sequence[str],
    *,
    group: str | None = None,
) -> str:
    bellhop.replay("send", "send-pending.json")
    if group is not None:
        assert cb("--as", "lead", "group", "create", group, "--open").code == 0
        for recipient in recipients:
            assert cb("--as", recipient, "group", "join", group).code == 0
        mentions = " ".join(f"@{recipient}" for recipient in recipients)
        sent = cb(
            "--as", "lead", "group", "send", group, f"{mentions} synthetic canary", "--json"
        ).json()["message"]["id"]
    else:
        (recipient,) = recipients
        sent = cb("--as", "lead", "dm", recipient, "synthetic canary", "--json").json()["message"][
            "id"
        ]
    assert isinstance(sent, str)
    with closing(open_store(store)) as conn:
        delete_message(conn, sent, "by mistake", CLOCK, sender=None)
        conn.execute("UPDATE receipts SET ping_state = 'confirmed' WHERE message_id = ?", (sent,))
    return sent


def test_worker_deduplicates_notice_warnings_and_backs_off_with_fake_clock(
    cb: Callboard,
    bellhop: FakeBellhop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path.resolve()
    config = _set_config('[federation]\nmachine = "laptop"\n')
    store = store_path(os.environ).resolve()
    seed(("lead", None), ("sam", "alpha"), ("tara", "beta"))
    first = _seed_pending_deletion(cb, bellhop, store, ("sam", "tara"), group="ops")
    second: str | None = None
    now = 100.0
    tick_times: list[float] = []
    sent_keys: list[str] = []
    err_lines: list[str] = []
    fail_ticks = {100.0, 104.0, 112.0, 128.0, 160.0, 220.0, 282.0}

    def send(_caller: Caller, args: Sequence[str], **_kwargs: object) -> Reply:
        key = args[args.index("--key") + 1]
        if key.startswith("delete:"):
            if not tick_times or tick_times[-1] != now:
                tick_times.append(now)
            if now in fail_ticks:
                raise BellhopNotStarted("bellhop not found on PATH", code="bellhop_failed")
            sent_keys.append(key)
        return Reply(
            0, {"status": "ok", "message": {"id": f"bh_{len(sent_keys) + 1:012x}", "state": "sent"}}
        )

    def advance(seconds: float) -> None:
        nonlocal now, second
        now += seconds
        if now == 282.0 and second is None:
            err_lines.extend(capsys.readouterr().err.splitlines())
            second = _seed_pending_deletion(cb, bellhop, store, ("sam",))
        if now > 286.0:
            raise KeyboardInterrupt

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    with pytest.raises(KeyboardInterrupt):
        cb(*_worker_args(config, store, _executable(root / "bellhop")))
    err_lines.extend(capsys.readouterr().err.splitlines())
    assert second is not None
    assert tick_times == [100.0, 104.0, 112.0, 128.0, 160.0, 220.0, 280.0, 282.0, 286.0]
    assert sorted(sent_keys) == sorted(
        [f"delete:{first}:sam", f"delete:{first}:tara", f"delete:{second}:sam"]
    )
    warning_first = f"callboard: {CLOCK} a deletion notice for {first} is pending; callboard admin deletion {first} lists it"
    warning_second = f"callboard: {CLOCK} a deletion notice for {second} is pending; callboard admin deletion {second} lists it"
    assert err_lines.count(warning_first) == 6
    assert err_lines.count(warning_second) == 1
    assert rows(
        "SELECT message_id, recipient, notice FROM deletion_recipients ORDER BY message_id, recipient"
    ) == [
        (first, "lead", "skipped"),
        (first, "sam", "stored"),
        (first, "tara", "stored"),
        (second, "lead", "skipped"),
        (second, "sam", "stored"),
    ]


def test_idle_worker_with_an_away_handle_reaches_its_peers_beside_another_writer(
    cb: Callboard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    config = _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", root))
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    reached: list[str] = []

    def stop_at_peer(_conn: object, _machine: str, scheduled: cli.PeerSchedule, *_: object) -> None:
        reached.append(scheduled.peer.name)
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_worker_peer", stop_at_peer)
    monkeypatch.setattr("callboard.store.FEDERATION_BUSY_SECONDS", 0.0)
    with closing(open_store(store)) as writer:
        pin_machine(writer, "laptop")
        set_away(writer, Away("sam", "busy", None, CLOCK))
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(KeyboardInterrupt):
            cb(*_worker_args(config, store, _executable(root / "bellhop")))
        writer.execute("ROLLBACK")
    assert reached == ["studio"]


@pytest.mark.parametrize(
    "direction",
    ["message_succeeds_notice_fails", "notice_succeeds_message_fails"],
)
def test_worker_resets_notify_backoff_on_mixed_notification_progress(
    cb: Callboard,
    bellhop: FakeBellhop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    direction: str,
) -> None:
    root = tmp_path.resolve()
    config = _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", root))
    store = store_path(os.environ).resolve()
    seed(("lead", None), ("sam", "alpha"), ("tara", "beta"))
    _receive_messages(store, "sam", 1, ping="idle")
    deleted = _seed_pending_deletion(cb, bellhop, store, ("tara",))
    now = 100.0
    tick_times: list[float] = []
    sent_keys: list[str] = []

    def send(_caller: Caller, args: Sequence[str], **_kwargs: object) -> Reply:
        if not tick_times or tick_times[-1] != now:
            tick_times.append(now)
        key = args[args.index("--key") + 1]
        is_notice = key.startswith("delete:")
        if now == 100.0:
            raise BellhopNotStarted("bellhop not found on PATH", code="bellhop_failed")
        if now == 104.0:
            if direction == "message_succeeds_notice_fails" and is_notice:
                raise BellhopNotStarted("bellhop not found on PATH", code="bellhop_failed")
            if direction == "notice_succeeds_message_fails" and not is_notice:
                raise BellhopNotStarted("bellhop not found on PATH", code="bellhop_failed")
        sent_keys.append(key)
        return Reply(
            0, {"status": "ok", "message": {"id": f"bh_{len(sent_keys):012x}", "state": "sent"}}
        )

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds
        if now > 106.0:
            raise KeyboardInterrupt

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    monkeypatch.setattr(cli, "exchange", lambda *args, **kwargs: {"roster": []})
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    with pytest.raises(KeyboardInterrupt):
        cb(*_worker_args(config, store, _executable(root / "bellhop")))
    assert tick_times == [100.0, 104.0, 106.0]
    assert sorted(sent_keys) == sorted(["cb_f00000000001:sam", f"delete:{deleted}:tara"])
    err = capsys.readouterr().err
    assert f"a deletion notice for {deleted} is pending" in err
    assert "ring not sent for sam (cb_f00000000001)" in err
    assert rows("SELECT ping_state FROM receipts WHERE message_id = 'cb_f00000000001'") == [
        ("sent",)
    ]
    assert rows("SELECT notice FROM deletion_recipients WHERE recipient = 'tara'") == [("stored",)]


def test_worker_continues_peer_scheduling_during_notice_backoff_and_delivers_after_window(
    cb: Callboard,
    bellhop: FakeBellhop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    config = _set_config('[federation]\nmachine = "laptop"\n' + _peer_config("studio", root))
    store = store_path(os.environ).resolve()
    seed(("lead", None), ("sam", "alpha"), ("tara", "beta"))
    deleted = _seed_pending_deletion(cb, bellhop, store, ("tara",))
    now = 100.0
    peer_times: list[tuple[float, str]] = []
    notify_events: list[tuple[float, str]] = []
    remote_seeded = False

    def exchange(
        _peer: Peer,
        _machine: str,
        operation: str,
        payload: Mapping[str, object],
        **_kwargs: object,
    ) -> dict[str, object]:
        peer_times.append((now, operation))
        if operation == DIRECTORY:
            return {"roster": [{"handle": "alex", "kind": "human"}]}
        return accepted(Request(operation, dict(payload)))

    def send(_caller: Caller, args: Sequence[str], **_kwargs: object) -> Reply:
        key = args[args.index("--key") + 1]
        notify_events.append((now, key))
        if key.startswith("delete:"):
            raise BellhopNotStarted("bellhop not found on PATH", code="bellhop_failed")
        return Reply(0, {"status": "ok", "message": {"id": "bh_000000000001", "state": "sent"}})

    def advance(seconds: float) -> None:
        nonlocal now, remote_seeded
        now += seconds
        if now == 106.0 and not remote_seeded:
            remote_seeded = True
            _receive_messages(store, "sam", 1, ping="idle")
            assert cb("--as", "lead", "dm", "studio/alex", "outbound during backoff").code == 0
        if now > 114.0:
            raise KeyboardInterrupt

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    monkeypatch.setattr(cli, "exchange", exchange)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    with pytest.raises(KeyboardInterrupt):
        cb(*_worker_args(config, store, _executable(root / "bellhop")))
    assert peer_times == [(100.0, DIRECTORY), (106.0, DELIVER_DM)]
    assert notify_events == [
        (100.0, f"delete:{deleted}:tara"),
        (104.0, f"delete:{deleted}:tara"),
        (112.0, "cb_f00000000001:sam"),
        (112.0, f"delete:{deleted}:tara"),
        (114.0, f"delete:{deleted}:tara"),
    ]
    assert rows("SELECT ping_state FROM receipts WHERE message_id = 'cb_f00000000001'") == [
        ("sent",)
    ]
    assert rows("SELECT notice FROM deletion_recipients WHERE recipient = 'tara'") == [("pending",)]


def _stamp(seconds: float) -> str:
    return (datetime(2026, 11, 14, 9, tzinfo=UTC) + timedelta(seconds=seconds)).strftime(STAMP)


def _directory_log(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    root: Path,
    respond: Callable[[Peer, float], str | None],
    until: float,
) -> list[str]:
    config = _set_config(
        '[federation]\nmachine = "laptop"\n'
        + _peer_config("studio", root)
        + _peer_config("shed", root)
    ).resolve()
    now = 0.0

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds
        if now >= until:
            raise KeyboardInterrupt

    def exchange(peer: Peer, *_args: object, **_options: object) -> dict[str, object]:
        error = respond(peer, now)
        if error is not None:
            raise ExchangeError("dial", error)
        return {"roster": []}

    monkeypatch.setattr(cli, "exchange", exchange)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    args = _worker_args(config, store_path(os.environ).resolve(), _executable(root / "bellhop"))
    runtime = Runtime(os.environ, lambda: _stamp(now), lambda: "token", lambda: "")
    with pytest.raises(KeyboardInterrupt):
        run(args, runtime)
    return capsys.readouterr().err.splitlines()


def test_worker_reports_each_directory_outage_without_repeating_every_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def respond(peer: Peer, now: float) -> str | None:
        if peer.name == "shed":
            return "shed unreachable" if now >= 1200 else None
        if 2000 <= now < 2500:
            return None
        return "connection refused" if now < 1500 else "timed out"

    assert _directory_log(monkeypatch, capsys, tmp_path.resolve(), respond, 3000) == [
        f"callboard: {_stamp(0)} federation worker started",
        f"callboard: {_stamp(0)} studio directory: connection refused",
        f"callboard: {_stamp(900)} studio directory: connection refused; failing since {_stamp(0)}",
        f"callboard: {_stamp(1200)} shed directory: shed unreachable",
        f"callboard: {_stamp(1500)} studio directory: timed out; failing since {_stamp(0)}",
        f"callboard: {_stamp(2040)} studio directory: recovered; had failed since {_stamp(0)}",
        f"callboard: {_stamp(2100)} shed directory: shed unreachable; failing since {_stamp(1200)}",
        f"callboard: {_stamp(2520)} studio directory: timed out",
    ]


@pytest.mark.parametrize(
    ("elapsed", "line"),
    [
        pytest.param(899.9, None, id="before-the-interval"),
        pytest.param(900.0, f"refused; failing since {CLOCK}", id="at-the-interval"),
    ],
)
def test_an_identical_directory_failure_waits_for_the_reminder(
    elapsed: float, line: str | None
) -> None:
    outage, _ = cli._directory_failed(None, "refused", 100.0, CLOCK)
    assert cli._directory_failed(outage, "refused", 100.0 + elapsed, _stamp(elapsed))[1] == line


@pytest.mark.parametrize(
    ("after_change", "lines"),
    [
        pytest.param("refused", ["refused"], id="still-failing"),
        pytest.param(None, [], id="healthy"),
    ],
)
def test_a_changed_peer_starts_without_the_earlier_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    after_change: str | None,
    lines: list[str],
) -> None:
    root = tmp_path.resolve()

    def respond(peer: Peer, now: float) -> str | None:
        if peer.name == "shed":
            return None
        if now >= 60 and peer.addresses == ("127.0.0.1",):
            _set_config(
                '[federation]\nmachine = "laptop"\n'
                + _peer_config("studio", root, "127.0.0.2")
                + _peer_config("shed", root)
            )
        return "refused" if peer.addresses == ("127.0.0.1",) else after_change

    assert _directory_log(monkeypatch, capsys, root, respond, 100) == [
        f"callboard: {_stamp(0)} federation worker started",
        f"callboard: {_stamp(0)} studio directory: refused",
        *(f"callboard: {_stamp(60)} studio directory: {line}" for line in lines),
    ]


@pytest.mark.parametrize("sinks", [(), ("--syslog",)], ids=["stderr", "syslog"])
@pytest.mark.parametrize(
    ("error", "messages"),
    [
        pytest.param(
            OSError("disk gone"),
            (
                "cannot start federation worker: disk gone",
                "cannot start federation worker: disk gone",
            ),
            id="os",
        ),
        pytest.param(
            sqlite3.OperationalError("disk I/O error"),
            ("store error: disk I/O error", "disk I/O error"),
            id="store",
        ),
    ],
)
def test_a_terminal_worker_error_reaches_each_sink_once(
    cb: Callboard,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sinks: tuple[str, ...],
    error: Exception,
    messages: tuple[str, str],
) -> None:
    printed, noticed = messages
    logged: list[str] = []

    def fail(*_args: object) -> None:
        raise error

    monkeypatch.setattr(cli, "_worker_loop", fail)
    monkeypatch.setattr("syslog.syslog", lambda _level, line: logged.append(line))
    config, store = _set_config().resolve(), store_path(os.environ).resolve()
    result = cb(*_worker_args(config, store, _executable(tmp_path.resolve() / "bellhop")), *sinks)
    assert result.code == 1
    assert result.err.splitlines() == [
        f"callboard: {CLOCK} federation worker started",
        f"callboard: {CLOCK} {printed}",
    ]
    assert logged == (
        [
            "callboard federation worker: federation worker started",
            f"callboard federation worker: {noticed}",
        ]
        if sinks
        else []
    )


@pytest.mark.parametrize(
    ("error", "code", "lines"),
    [
        pytest.param(RuntimeError("bug"), 1, ["internal error: RuntimeError: bug"], id="internal"),
        pytest.param(
            RuntimeError("bug\nmore"),
            1,
            ["internal error: RuntimeError: bug", "more"],
            id="multiline",
        ),
        pytest.param(KeyboardInterrupt(), 130, ["interrupted"], id="interrupt"),
    ],
)
def test_worker_errors_outside_dispatch_carry_the_time(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    code: int,
    lines: list[str],
) -> None:
    def fail(*_args: object) -> int:
        raise error

    monkeypatch.setattr("callboard.cli.run", fail)
    monkeypatch.setattr("callboard.cli.utc_now", lambda: CLOCK)
    assert main(["federation", "worker"]) == code
    assert capsys.readouterr().err.splitlines() == [f"callboard: {CLOCK} {line}" for line in lines]
