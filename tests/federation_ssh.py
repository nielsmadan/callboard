import json
import os
import pwd
import shlex
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from callboard.config import Peer
from callboard.paths import config_path, store_path
from helpers import FAKES

ENABLE_SSH_TESTS = os.environ.get("CALLBOARD_TEST_SSH") == "1"
LOCAL_ADDRESS = "127.0.0.1"
SOURCE = Path(__file__).resolve().parents[1] / "src"
CLI = (sys.executable, "-m", "callboard")


@dataclass(frozen=True)
class SshHost:
    machine: str
    root: Path
    port: int

    @property
    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "PYTHONPATH": str(SOURCE),
            "PATH": os.pathsep.join((str(FAKES), str(Path(sys.executable).parent), os.defpath)),
            "FAKE_BELLHOP_LOG": str(self.root / "bells.jsonl"),
            "FAKE_BELLHOP_WHOAMI": "whoami.json",
            "FAKE_BELLHOP_SESSIONS": "sessions.json",
            "FAKE_BELLHOP_AGENTS": "agents.json",
            "FAKE_BELLHOP_SEND": "send-confirmed.json",
            "FAKE_BELLHOP_STATUS": "status-confirmed.json",
            "FAKE_BELLHOP_KEYED_IDS": "1",
        }

    @property
    def config(self) -> Path:
        return config_path(self.env)

    @property
    def store(self) -> Path:
        return store_path(self.env)

    def run(
        self,
        *args: str,
        data: bytes = b"",
        env: Mapping[str, str] | None = None,
        program: Path | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        environment = {**self.env, **(env or {})}
        if program is not None:
            environment.pop("PYTHONPATH")
        return subprocess.run(
            [*(CLI if program is None else (str(program),)), *args],
            input=data,
            capture_output=True,
            env=environment,
            timeout=25,
            check=False,
        )


def _port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOCAL_ADDRESS, 0))
        return int(sock.getsockname()[1])


def _ensure_listening(process: subprocess.Popen[bytes], port: int, log: Path) -> None:
    deadline = time.monotonic() + 5
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with socket.create_connection((LOCAL_ADDRESS, port), timeout=0.05):
                return
        except OSError:
            time.sleep(0.02)
    raise AssertionError(f"disposable sshd did not start: {log.read_text(encoding='utf-8')}")


@dataclass
class SshNetwork:
    root: Path
    sshd: str
    keygen: str
    user: str
    servers: list[subprocess.Popen[bytes]] = field(default_factory=list, repr=False)

    def make_key(self, path: Path) -> Path:
        subprocess.run(
            [self.keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
            capture_output=True,
            env={"PATH": os.defpath},
            timeout=5,
            check=True,
        )
        return path.with_suffix(".pub")

    def host(self, machine: str) -> SshHost:
        host = SshHost(machine, self.root / machine, _port())
        host.root.mkdir(mode=0o700)
        host.config.parent.mkdir(mode=0o700, parents=True)
        host.config.write_text(f"[federation]\nmachine = {json.dumps(machine)}\n", encoding="utf-8")
        self.make_key(host.root / "host_key")
        (host.root / "authorized_keys").touch(mode=0o600)
        self._start(host)
        return host

    def _start(self, host: SshHost) -> None:
        config = host.root / "sshd_config"
        host_key, allowed = (
            shlex.quote(str(host.root / name)) for name in ("host_key", "authorized_keys")
        )
        config.write_text(
            f"ListenAddress {LOCAL_ADDRESS}\nPort {host.port}\nHostKey {host_key}\n"
            f"AuthorizedKeysFile {allowed}\nAllowUsers {self.user}\n"
            "StrictModes no\nAuthenticationMethods publickey\nPasswordAuthentication no\n"
            "KbdInteractiveAuthentication no\nUsePAM no\nDisableForwarding yes\n"
            "PermitTTY no\nPermitUserEnvironment no\nPermitUserRC no\nPrintMotd no\n"
            "PrintLastLog no\nLoginGraceTime 5\nLogLevel VERBOSE\n"
            f"PidFile {shlex.quote(str(host.root / 'sshd.pid'))}\n",
            encoding="utf-8",
        )
        log = host.root / "sshd.log"
        with log.open("wb") as output:
            process = subprocess.Popen(
                [self.sshd, "-D", "-e", "-f", str(config)],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env={"PATH": os.defpath, "LC_ALL": "C"},
                start_new_session=True,
            )
        self.servers.append(process)
        _ensure_listening(process, host.port, log)

    def _authorize(self, caller: SshHost, recipient: SshHost, public_key: Path) -> None:
        env = shlex.join(
            ["/usr/bin/env", "-i", *(f"{key}={value}" for key, value in recipient.env.items())]
        )
        command = (
            env
            + ' SSH_ORIGINAL_COMMAND="${SSH_ORIGINAL_COMMAND-}" '
            + shlex.join(
                [
                    *CLI,
                    "federation",
                    "receive",
                    caller.machine,
                    "--config",
                    str(recipient.config),
                    "--store",
                    str(recipient.store),
                ]
            )
        )
        quoted = command.replace("\\", "\\\\").replace('"', '\\"')
        with (recipient.root / "authorized_keys").open("a", encoding="utf-8") as keys:
            keys.write(f'restrict,command="{quoted}" {public_key.read_text(encoding="utf-8")}')

    def connect(
        self,
        caller: SshHost,
        recipient: SshHost,
        *,
        addresses: tuple[str, ...] = (LOCAL_ADDRESS,),
        allow_wake: bool = False,
        allow_interrupt: bool = False,
    ) -> Peer:
        identity = caller.root / f"key for {recipient.machine}"
        public_key = self.make_key(identity)
        self._authorize(caller, recipient, public_key)
        pin = caller.root / f"pin for {recipient.machine}"
        public = (recipient.root / "host_key.pub").read_text(encoding="utf-8")
        pin.write_text(f"{recipient.machine} {public}", encoding="utf-8")
        with caller.config.open("a", encoding="utf-8") as config:
            config.write(
                f"\n[federation.peers.{recipient.machine}]\nuser = {json.dumps(self.user)}\n"
                f"addresses = {json.dumps(addresses)}\nport = {recipient.port}\n"
                f"identity_file = {json.dumps(str(identity))}\nknown_hosts_file = {json.dumps(str(pin))}\n"
                f"allow_wake = {json.dumps(allow_wake)}\nallow_interrupt = {json.dumps(allow_interrupt)}\n"
            )
        return Peer(
            recipient.machine,
            self.user,
            addresses,
            recipient.port,
            identity,
            pin,
            allow_wake,
            allow_interrupt,
        )

    def close(self) -> None:
        for process in self.servers:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@pytest.fixture
def ssh_network(tmp_path: Path) -> Iterator[SshNetwork]:
    if not ENABLE_SSH_TESTS:
        pytest.skip("set CALLBOARD_TEST_SSH=1 in a disposable OpenSSH test environment")
    sshd = shutil.which("sshd", path="/usr/sbin:/usr/bin:/sbin:/bin")
    keygen = shutil.which("ssh-keygen")
    if sshd is None or keygen is None or shutil.which("ssh") is None:
        pytest.skip("OpenSSH client, sshd and ssh-keygen are required")
    network = SshNetwork(tmp_path.resolve(), sshd, keygen, pwd.getpwuid(os.geteuid()).pw_name)
    try:
        yield network
    finally:
        network.close()
