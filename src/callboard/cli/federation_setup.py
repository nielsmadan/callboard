import argparse
import base64
import os
import plistlib
import shlex
import stat
import sys
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from callboard.config import Federation, load_receiver_config
from callboard.errors import CallboardError
from callboard.models import Runtime
from callboard.paths import (
    checked_executable,
    config_path,
    require_absolute,
    store_path,
)
from callboard.refs import NAME
from callboard.trusted_paths import resolved_search_path

LABEL = "io.github.nielsmadan.callboard.federation"
ENV_PROGRAM = "/usr/bin/env"
ED25519_PREFIX = b"\0\0\0\x0bssh-ed25519\0\0\0\x20"
PUBLIC_KEY_LIMIT = 1024
AUTHORIZED_KEY_LIMIT = 8192
ENV_DIRS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "BELLHOP_RUNTIME_DIR")


@dataclass(frozen=True)
class Programs:
    program: Path
    config: Path
    store: Path

    def paths(self) -> tuple[str, ...]:
        return "--config", str(self.config), "--store", str(self.store)


def _local_paths(program: Path, env: Mapping[str, str]) -> tuple[Programs, Federation | None]:
    try:
        config = require_absolute(config_path(env))
        store = require_absolute(store_path(env))
    except ValueError as error:
        raise CallboardError(str(error), code="invalid_environment") from error
    federation = load_receiver_config(config).federation
    installer_uids = federation.trusted_install_uids if federation is not None else frozenset()
    checked_executable(program, trusted_install_uids=installer_uids)
    return Programs(program, config, store), federation


def _launcher(paths: Programs, installers: frozenset[int]) -> tuple[str, ...]:
    base_python = Path(getattr(sys, "_base_executable", sys.executable))
    interpreter = checked_executable(base_python, trusted_install_uids=installers)
    source = files("callboard").joinpath("trusted_paths.py").read_bytes()
    payload = base64.b64encode(zlib.compress(source)).decode("ascii")
    script = f"import base64,zlib;exec(zlib.decompress(base64.b64decode('{payload}')))"
    return str(interpreter), "-I", "-S", "-c", script, str(paths.config), str(paths.program)


def _service_environment(
    env: Mapping[str, str], bins: Sequence[Path], trusted_install_uids: frozenset[int]
) -> tuple[str, ...]:
    try:
        home = require_absolute(Path(env.get("HOME") or Path.home()))
        overrides = [
            f"{key}={require_absolute(Path(env[key]))}" for key in ENV_DIRS if env.get(key)
        ]
        directories = [str(directory) for directory in dict.fromkeys(bins)]
        if any(os.pathsep in directory for directory in directories):
            raise ValueError("an executable directory contains the PATH separator")
        path = os.pathsep.join(dict.fromkeys([*directories, "/usr/bin", "/bin"]))
        resolved_search_path(path, trusted_install_uids)
    except (OSError, ValueError) as error:
        raise CallboardError(str(error), code="invalid_environment") from error
    return f"HOME={home}", f"PATH={path}", *overrides


def _systemd_argument(value: str) -> str:
    quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{quoted}"'


def _systemd(arguments: Sequence[str]) -> str:
    quoted = " ".join(map(_systemd_argument, arguments))
    return (
        "[Unit]\n"
        "Description=Callboard federation worker\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "WorkingDirectory=/\n"
        "UMask=0077\n"
        f"ExecStart=:{ENV_PROGRAM} {quoted}\n"
        "Restart=always\n"
        "RestartSec=5s\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target"
    )


def _launchd(arguments: Sequence[str]) -> str:
    return (
        plistlib.dumps(
            {
                "Label": LABEL,
                "ProgramArguments": [ENV_PROGRAM, *arguments, "--syslog"],
                "WorkingDirectory": "/",
                "KeepAlive": True,
                "ThrottleInterval": 5,
                "Umask": 0o077,
            }
        )
        .decode()
        .rstrip()
    )


def render_service(args: argparse.Namespace, runtime: Runtime) -> int:
    paths, federation = _local_paths(args.program, runtime.env)
    if federation is None:
        raise CallboardError(
            "configure federation before rendering a service", code="invalid_config"
        )
    checked_executable(args.bellhop, trusted_install_uids=federation.trusted_install_uids)
    environment = _service_environment(
        runtime.env,
        (args.bellhop.parent, args.program.parent, *args.bin_dir),
        federation.trusted_install_uids,
    )
    arguments = (
        "-i",
        *environment,
        *_launcher(paths, federation.trusted_install_uids),
        "federation",
        "worker",
        *paths.paths(),
        "--bellhop",
        str(args.bellhop),
    )
    print(_launchd(arguments) if args.manager == "launchd" else _systemd(arguments))
    return 0


def _read_pubkey(path: Path) -> str:
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("expected a regular public key file")
            data = source.read(PUBLIC_KEY_LIMIT + 1)
        if len(data) > PUBLIC_KEY_LIMIT:
            raise ValueError("public key file is too large")
        lines = data.splitlines()
        if len(lines) != 1:
            raise ValueError("expected one ssh-ed25519 public key line")
        fields = lines[0].split(maxsplit=2)
        kind, *key_fields = fields if fields else (b"",)
        if kind != b"ssh-ed25519" or not key_fields:
            raise ValueError("expected an ssh-ed25519 public key")
        encoded = key_fields[0]
        key = base64.b64decode(encoded, validate=True)
        if len(key) != len(ED25519_PREFIX) + 32 or not key.startswith(ED25519_PREFIX):
            raise ValueError("invalid ssh-ed25519 public key")
    except (OSError, ValueError) as error:
        raise CallboardError(f"cannot read public key {path}: {error}", code="usage") from error
    return f"ssh-ed25519 {base64.b64encode(key).decode('ascii')}"


def authorize_key(args: argparse.Namespace, runtime: Runtime) -> int:
    if NAME.fullmatch(args.peer) is None:
        raise CallboardError("invalid federation peer name", code="usage")
    paths, federation = _local_paths(args.program, runtime.env)
    if federation is None or not any(peer.name == args.peer for peer in federation.peers):
        raise CallboardError("unknown federation peer", code="unknown_handle")
    key = _read_pubkey(args.public_key)
    receive = shlex.join(
        [
            *_launcher(paths, federation.trusted_install_uids),
            "federation",
            "receive",
            args.peer,
            *paths.paths(),
        ]
    )
    command = (
        f'exec {ENV_PROGRAM} -i PATH=/usr/bin:/bin SSH_ORIGINAL_COMMAND="${{SSH_ORIGINAL_COMMAND-}}" '
        + receive
    )
    escaped = command.replace("\\", "\\\\").replace('"', '\\"')
    entry = f'restrict,command="{escaped}" {key} callboard-{args.peer}'
    if len(entry.encode("utf-8")) >= AUTHORIZED_KEY_LIMIT:
        raise CallboardError(
            "generated authorized key exceeds the OpenSSH line limit", code="usage"
        )
    print(entry)
    return 0
