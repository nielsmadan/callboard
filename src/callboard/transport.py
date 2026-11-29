import ipaddress
import json
import os
import re
import selectors
import socket
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from itertools import chain, pairwise
from pathlib import Path
from typing import Literal, NoReturn

from callboard.config import Peer
from callboard.models import RosterEntry
from callboard.refs import NAME

PROTOCOL_VERSION = 1
SSH_COMMAND = "callboard-federation-v1"
DIRECTORY = "directory"
DIRECTORY_PAGE = "directory_page"
MAX_FRAME_BYTES = 256 * 1024
MAX_ROSTER_ENTRIES = 2_048
_ROSTER_REVISION = re.compile(r"[0-9a-f]{32}")
MAX_DIAGNOSTICS_BYTES = 32 * 1024
SSH_FAILURE = 255
CONNECT_SECONDS = 3
LOOKUP_SECONDS = 3.0
EXCHANGE_SECONDS = 15.0
IO_CHUNK = 16 * 1024

type FailureKind = Literal["dial", "ssh", "timeout", "protocol", "rejected", "temporary"]
type Refusal = Literal["rejected", "temporary"]


class ExchangeError(Exception):
    def __init__(self, kind: FailureKind, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.code = kind if code is None else code


@dataclass(frozen=True)
class Request:
    operation: str
    payload: dict[str, object]


def _envelope(machine: str) -> dict[str, object]:
    return {"version": PROTOCOL_VERSION, "machine": machine}


def _encode(value: Mapping[str, object]) -> bytes:
    try:
        data = (json.dumps(dict(value), separators=(",", ":"), allow_nan=False) + "\n").encode()
    except (TypeError, ValueError, RecursionError) as error:
        raise ExchangeError("protocol", "cannot encode federation frame") from error
    if len(data) > MAX_FRAME_BYTES:
        raise ExchangeError("protocol", "federation frame exceeds the byte limit")
    return data


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON key")
    return value


def _invalid_constant(_value: str) -> NoReturn:
    raise ValueError("non-finite JSON number")


def _decode(data: bytes, machine: str) -> dict[str, object]:
    if len(data) > MAX_FRAME_BYTES:
        raise ExchangeError("protocol", "federation frame exceeds the byte limit")
    try:
        value: object = json.loads(
            data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError) as error:
        raise ExchangeError("protocol", "invalid federation JSON") from error
    if not isinstance(value, dict):
        raise ExchangeError("protocol", "federation frame must be an object")
    version = value.get("version")
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise ExchangeError("protocol", "unsupported federation protocol version")
    if value.get("machine") != machine:
        raise ExchangeError("protocol", "federation machine does not match the authenticated peer")
    return value


def encode_request(machine: str, operation: str, payload: Mapping[str, object]) -> bytes:
    return _encode({**_envelope(machine), "operation": operation, "payload": dict(payload)})


def decode_request(data: bytes, peer: str) -> Request:
    value = _decode(data, peer)
    operation, payload = value.get("operation"), value.get("payload")
    if (
        value.keys() != {"version", "machine", "operation", "payload"}
        or not isinstance(operation, str)
        or NAME.fullmatch(operation) is None
        or not isinstance(payload, dict)
    ):
        raise ExchangeError("protocol", "invalid federation request")
    return Request(operation, payload)


def encode_response(machine: str, payload: Mapping[str, object]) -> bytes:
    return _encode({**_envelope(machine), "status": "ok", "payload": dict(payload)})


def encode_refusal(machine: str, status: Refusal, code: str) -> bytes:
    return _encode({**_envelope(machine), "status": status, "error": code})


def decode_response(data: bytes, peer: str) -> dict[str, object]:
    value = _decode(data, peer)
    status, payload, code = value.get("status"), value.get("payload"), value.get("error")
    if (
        status == "ok"
        and value.keys() == {"version", "machine", "status", "payload"}
        and isinstance(payload, dict)
    ):
        return payload
    if (
        status in ("rejected", "temporary")
        and value.keys() == {"version", "machine", "status", "error"}
        and isinstance(code, str)
        and NAME.fullmatch(code) is not None
    ):
        raise ExchangeError(status, f"peer reported {code}", code=code)
    raise ExchangeError("protocol", "invalid federation response")


def directory_payload(roster: Sequence[RosterEntry]) -> dict[str, object]:
    if len(roster) > MAX_ROSTER_ENTRIES:
        raise ExchangeError(
            "temporary", "peer directory exceeds the entry limit", code="roster_limit"
        )
    return {"roster": [{"handle": entry.handle, "kind": entry.kind} for entry in roster]}


def decode_directory(payload: Mapping[str, object]) -> tuple[RosterEntry, ...]:
    if payload.keys() != {"roster"}:
        raise ExchangeError("protocol", "invalid peer directory")
    return _decode_roster(payload["roster"])


def _decode_roster(roster: object) -> tuple[RosterEntry, ...]:
    if not isinstance(roster, list) or len(roster) > MAX_ROSTER_ENTRIES:
        raise ExchangeError("protocol", "invalid peer directory")
    entries: list[RosterEntry] = []
    for row in roster:
        if not isinstance(row, dict) or row.keys() != {"handle", "kind"}:
            raise ExchangeError("protocol", "invalid peer directory entry")
        handle, kind = row["handle"], row["kind"]
        if (
            not isinstance(handle, str)
            or NAME.fullmatch(handle) is None
            or kind not in ("agent", "human")
        ):
            raise ExchangeError("protocol", "invalid peer directory entry")
        entries.append(RosterEntry(handle, kind))
    if len({entry.handle for entry in entries}) != len(entries):
        raise ExchangeError("protocol", "duplicate handle in peer directory")
    return tuple(entries)


@dataclass(frozen=True)
class DirectoryCursor:
    revision: str
    after: str

    def payload(self) -> dict[str, object]:
        return {"revision": self.revision, "after": self.after}


@dataclass(frozen=True)
class DirectoryPage:
    roster: tuple[RosterEntry, ...]
    next_cursor: DirectoryCursor | None


def decode_directory_cursor(payload: Mapping[str, object]) -> DirectoryCursor | None:
    if not payload:
        return None
    revision, after = payload.get("revision"), payload.get("after")
    if (
        payload.keys() != {"revision", "after"}
        or not isinstance(revision, str)
        or _ROSTER_REVISION.fullmatch(revision) is None
        or not isinstance(after, str)
        or NAME.fullmatch(after) is None
    ):
        raise ExchangeError("rejected", "invalid directory cursor", code="invalid_request")
    return DirectoryCursor(revision, after)


def directory_page_payload(revision: str, roster: Sequence[RosterEntry]) -> dict[str, object]:
    return {
        **directory_payload(roster[:MAX_ROSTER_ENTRIES]),
        "revision": revision,
        "more": len(roster) > MAX_ROSTER_ENTRIES,
    }


def decode_directory_page(
    payload: Mapping[str, object], cursor: DirectoryCursor | None
) -> DirectoryPage:
    revision, more = payload.get("revision"), payload.get("more")
    if (
        payload.keys() != {"revision", "roster", "more"}
        or not isinstance(revision, str)
        or _ROSTER_REVISION.fullmatch(revision) is None
        or not isinstance(more, bool)
        or (cursor is not None and revision != cursor.revision)
    ):
        raise ExchangeError("protocol", "invalid peer directory page")
    entries = _decode_roster(payload["roster"])
    if (
        (more and len(entries) != MAX_ROSTER_ENTRIES)
        or (cursor is not None and (not entries or entries[0].handle <= cursor.after))
        or any(first.handle >= second.handle for first, second in pairwise(entries))
    ):
        raise ExchangeError("protocol", "invalid peer directory page order")
    return DirectoryPage(entries, DirectoryCursor(revision, entries[-1].handle) if more else None)


def _ssh_path(path: Path) -> str:
    escaped = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def ssh_argv(peer: Peer, address: str) -> list[str]:
    options = (
        "BatchMode=yes",
        "ClearAllForwardings=yes",
        "IdentitiesOnly=yes",
        "IdentityAgent=none",
        f"IdentityFile={_ssh_path(peer.identity_file)}",
        "CertificateFile=none",
        "PreferredAuthentications=publickey",
        f"HostKeyAlias={peer.name}",
        "StrictHostKeyChecking=yes",
        "CheckHostIP=no",
        "VerifyHostKeyDNS=no",
        "UpdateHostKeys=no",
        f"GlobalKnownHostsFile={os.devnull}",
        f"UserKnownHostsFile={_ssh_path(peer.known_hosts_file)}",
        "ConnectionAttempts=1",
        f"ConnectTimeout={CONNECT_SECONDS}",
    )
    return [
        "ssh",
        "-F",
        os.devnull,
        "-T",
        "-v",
        "-e",
        "none",
        "-l",
        peer.user,
        "-p",
        str(peer.port),
        *chain.from_iterable(("-o", option) for option in options),
        "--",
        address,
        SSH_COMMAND,
    ]


def seconds_left(deadline: float, now: Callable[[], float] = time.monotonic) -> float:
    seconds = deadline - now()
    if seconds <= 0:
        raise ExchangeError("timeout", "federation exchange timed out")
    return seconds


def _ready(
    selector: selectors.BaseSelector, deadline: float, now: Callable[[], float]
) -> list[tuple[selectors.SelectorKey, int]]:
    ready = selector.select(seconds_left(deadline, now))
    if not ready:
        raise ExchangeError("timeout", "federation exchange timed out")
    return ready


def _read_chunk(fd: int, data: bytearray, limit: int) -> bool:
    try:
        chunk = os.read(fd, min(IO_CHUNK, limit + 1 - len(data)))
    except BlockingIOError:
        return True
    data.extend(chunk)
    if len(data) > limit:
        raise ExchangeError("protocol", "federation stream exceeds the byte limit")
    return bool(chunk)


def _write_chunk(fd: int, remaining: memoryview) -> int:
    try:
        return os.write(fd, remaining[:IO_CHUNK])
    except BlockingIOError:
        return 0


def read_frame(fd: int, deadline: float, *, now: Callable[[], float] = time.monotonic) -> bytes:
    data = bytearray()
    blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        with selectors.PollSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while True:
                _ready(selector, deadline, now)
                if not _read_chunk(fd, data, MAX_FRAME_BYTES):
                    return bytes(data)
    finally:
        os.set_blocking(fd, blocking)


def write_frame(
    fd: int, data: bytes, deadline: float, *, now: Callable[[], float] = time.monotonic
) -> None:
    if len(data) > MAX_FRAME_BYTES:
        raise ExchangeError("protocol", "federation frame exceeds the byte limit")
    remaining = memoryview(data)
    blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        with selectors.PollSelector() as selector:
            selector.register(fd, selectors.EVENT_WRITE)
            while remaining:
                _ready(selector, deadline, now)
                remaining = remaining[_write_chunk(fd, remaining) :]
    finally:
        os.set_blocking(fd, blocking)


@dataclass(frozen=True)
class _SshResult:
    status: int
    response: bytes
    diagnostics: bytes


def _collect(
    process: subprocess.Popen[bytes], data: bytes, deadline: float, now: Callable[[], float]
) -> _SshResult:
    source, stdout, stderr = process.stdin, process.stdout, process.stderr
    if source is None or stdout is None or stderr is None:
        raise RuntimeError("missing SSH pipes")
    response, diagnostics = bytearray(), bytearray()
    input_fd = source.fileno()
    readers = {
        stdout.fileno(): (response, MAX_FRAME_BYTES),
        stderr.fileno(): (diagnostics, MAX_DIAGNOSTICS_BYTES),
    }
    remaining = memoryview(data)
    with selectors.PollSelector() as selector:
        os.set_blocking(input_fd, False)
        selector.register(input_fd, selectors.EVENT_WRITE)
        for fd in readers:
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ)
        while selector.get_map():
            for key, event in _ready(selector, deadline, now):
                fd = key.fd
                if event == selectors.EVENT_WRITE:
                    try:
                        remaining = remaining[_write_chunk(fd, remaining) :]
                    except BrokenPipeError:
                        remaining = memoryview(b"")
                    if not remaining:
                        selector.unregister(fd)
                        source.close()
                elif not _read_chunk(fd, *readers[fd]):
                    selector.unregister(fd)
    return _SshResult(
        process.wait(timeout=seconds_left(deadline, now)), bytes(response), bytes(diagnostics)
    )


def _ssh(
    argv: Sequence[str], data: bytes, deadline: float, *, now: Callable[[], float] = time.monotonic
) -> _SshResult:
    try:
        with subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"LC_ALL": "C", "PATH": os.defpath},
            start_new_session=True,
        ) as process:
            try:
                return _collect(process, data, deadline, now)
            finally:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        process.kill()
    except subprocess.TimeoutExpired as error:
        raise ExchangeError("timeout", "federation exchange timed out") from error
    except OSError as error:
        raise ExchangeError("ssh", "cannot run ssh for federation") from error


_RESOLVE_ADDRESS = """
import socket
import sys

try:
    addresses = socket.getaddrinfo(sys.argv[1], None, type=socket.SOCK_STREAM)
except socket.gaierror:
    sys.exit(0)
for family, _, _, _, address in addresses:
    if family in (socket.AF_INET, socket.AF_INET6):
        print(socket.getnameinfo(address, socket.NI_NUMERICHOST | socket.NI_NUMERICSERV)[0])
"""


def _resolve(address: str, timeout: float) -> tuple[str, ...]:
    try:
        numeric = ipaddress.ip_address(address)
    except ValueError:
        pass
    else:
        if isinstance(numeric, ipaddress.IPv6Address):
            host = socket.inet_ntop(socket.AF_INET6, numeric.packed)
            scope = f"%{numeric.scope_id}" if numeric.scope_id else ""
            return (host + scope,)
        return (str(numeric),)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-c", _RESOLVE_ADDRESS, address],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C", "PATH": os.defpath},
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ()
    except OSError as error:
        raise ExchangeError("ssh", "cannot run hostname lookup for federation") from error
    if result.returncode != 0:
        raise ExchangeError("ssh", "hostname lookup did not complete")
    return tuple(dict.fromkeys(result.stdout.decode("ascii").splitlines()))


def _route_candidates(
    address: str, deadline: float, *, has_fallback: bool, now: Callable[[], float]
) -> Iterator[str]:
    remaining = seconds_left(deadline, now)
    if has_fallback:
        remaining /= 2
    yield from _resolve(address, min(LOOKUP_SECONDS, remaining))


def _dial_failed(result: _SshResult, address: str, port: int) -> bool:
    if result.status != SSH_FAILURE or result.response:
        return False
    lines = result.diagnostics.splitlines()
    # Direct OpenSSH logs this before processing any packet from the server.
    if not lines or b"debug1: Connection established." in lines:
        return False
    connect = f"ssh: connect to host {address.lower()} port {port}: ".encode()
    return lines[-1].startswith(connect)


def exchange(
    peer: Peer,
    machine: str,
    operation: str,
    payload: Mapping[str, object],
    *,
    timeout: float = EXCHANGE_SECONDS,
    now: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    data = encode_request(machine, operation, payload)
    deadline = now() + timeout
    routes = deque(
        _route_candidates(address, deadline, has_fallback=index + 1 < len(peer.addresses), now=now)
        for index, address in enumerate(peer.addresses)
    )
    while routes:
        route = routes.popleft()
        candidate = next(route, None)
        if candidate is None:
            continue
        seconds_left(deadline, now)
        result = _ssh(ssh_argv(peer, candidate), data, deadline, now=now)
        if result.status == 0:
            return decode_response(result.response, peer.name)
        if not _dial_failed(result, candidate, peer.port):
            raise ExchangeError("ssh", "ssh did not complete the federation exchange")
        routes.append(route)
    raise ExchangeError("dial", "could not connect to any configured peer address")
