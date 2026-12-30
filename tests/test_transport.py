import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from callboard.config import Peer
from callboard.models import RosterEntry
from callboard.transport import (
    DIRECTORY,
    MAX_DIAGNOSTICS_BYTES,
    MAX_FRAME_BYTES,
    MAX_ROSTER_ENTRIES,
    SSH_COMMAND,
    DirectoryCursor,
    ExchangeError,
    Request,
    _ssh,
    _SshResult,
    decode_directory,
    decode_directory_cursor,
    decode_directory_page,
    decode_request,
    decode_response,
    directory_page_payload,
    directory_payload,
    encode_refusal,
    encode_request,
    encode_response,
    exchange,
    ssh_argv,
    write_frame,
)


@pytest.fixture
def peer(tmp_path: Path) -> Peer:
    return Peer(
        "studio",
        "remote-user",
        ("::1", "100.1.2.3"),
        2022,
        tmp_path / "key with spaces",
        tmp_path / "pins",
    )


def test_ssh_uses_only_the_dedicated_identity_and_stable_peer_pin(peer: Peer) -> None:
    argv = ssh_argv(peer, peer.addresses[1])
    options = {value for index, value in enumerate(argv) if argv[index - 1] == "-o"}
    assert argv[:4] == ["ssh", "-F", os.devnull, "-T"]
    assert argv[-3:] == ["--", "100.1.2.3", SSH_COMMAND]
    assert {
        "BatchMode=yes",
        "ClearAllForwardings=yes",
        "IdentitiesOnly=yes",
        "IdentityAgent=none",
        f'IdentityFile="{peer.identity_file}"',
        "CertificateFile=none",
        "PreferredAuthentications=publickey",
        "HostKeyAlias=studio",
        "StrictHostKeyChecking=yes",
        "CheckHostIP=no",
        "VerifyHostKeyDNS=no",
        "UpdateHostKeys=no",
        f"GlobalKnownHostsFile={os.devnull}",
        f'UserKnownHostsFile="{peer.known_hosts_file}"',
    } <= options


@pytest.mark.parametrize(
    "reason",
    [
        b"ssh: connect to host ::1 port 2022: Connection refused\n",
        b"ssh: connect to host ::1 port 2022: Operation timed out\n",
        b"ssh: connect to host ::1 port 2022: Cannot assign requested address\n",
        b"ssh: connect to host ::1 port 2022: Invalid argument\n",
    ],
)
@pytest.mark.parametrize("configured", ["::1", "0:0:0:0:0:0:0:1", "::0001"])
def test_dial_failures_fall_back_to_the_next_address(
    peer: Peer, reason: bytes, configured: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = replace(peer, addresses=(configured, "100.1.2.3"))
    attempts: list[str] = []
    deadlines: list[float] = []

    def ssh(argv: Sequence[str], frame: bytes, deadline: float, **_options: object) -> _SshResult:
        attempts.append(argv[-2])
        deadlines.append(deadline)
        assert decode_request(frame, "laptop") == Request(DIRECTORY, {})
        if argv[-2] != "100.1.2.3":
            return _SshResult(255, b"", reason)
        return _SshResult(0, encode_response("studio", {"roster": []}), b"")

    monkeypatch.setattr("callboard.transport._ssh", ssh)
    assert exchange(peer, "laptop", DIRECTORY, {}) == {"roster": []}
    assert attempts == ["::1", "100.1.2.3"]
    assert deadlines == [deadlines[0], deadlines[0]]


@pytest.mark.parametrize("resolver", ["import time; time.sleep(30)", "raise SystemExit(0)"])
def test_unavailable_hostname_lookup_leaves_time_for_the_next_address(
    peer: Peer, resolver: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = replace(peer, addresses=("studio.local", "100.1.2.3"))
    attempts: list[str] = []

    def ssh(argv: Sequence[str], _data: bytes, deadline: float, **_options: object) -> _SshResult:
        attempts.append(argv[-2])
        assert time.monotonic() < deadline
        return _SshResult(0, encode_response("studio", {"roster": []}), b"")

    monkeypatch.setattr("callboard.transport._RESOLVE_ADDRESS", resolver)
    monkeypatch.setattr("callboard.transport.LOOKUP_SECONDS", 0.2)
    monkeypatch.setattr("callboard.transport._ssh", ssh)
    assert exchange(peer, "laptop", DIRECTORY, {}, timeout=2) == {"roster": []}
    assert attempts == ["100.1.2.3"]


def test_connection_timeout_ends_the_exchange(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[str] = []

    def ssh(argv: Sequence[str], _data: bytes, _deadline: float, **_options: object) -> _SshResult:
        attempts.append(argv[-2])
        raise ExchangeError("timeout", "federation exchange timed out")

    monkeypatch.setattr("callboard.transport._ssh", ssh)
    with pytest.raises(ExchangeError) as failure:
        exchange(peer, "laptop", DIRECTORY, {})
    assert (failure.value.kind, attempts) == ("timeout", ["::1"])


def test_hostname_uses_resolved_candidates_in_order(
    peer: Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = replace(peer, addresses=("studio.local",))
    attempts: list[str] = []

    def ssh(argv: Sequence[str], _data: bytes, _deadline: float, **_options: object) -> _SshResult:
        attempts.append(argv[-2])
        assert "HostKeyAlias=studio" in argv
        if argv[-2] == "::1":
            return _SshResult(255, b"", b"ssh: connect to host ::1 port 2022: Connection refused\n")
        return _SshResult(0, encode_response("studio", {"roster": []}), b"")

    monkeypatch.setattr("callboard.transport._RESOLVE_ADDRESS", r'print("::1\n::1\n100.1.2.3")')
    monkeypatch.setattr("callboard.transport._ssh", ssh)
    assert exchange(peer, "laptop", DIRECTORY, {}) == {"roster": []}
    assert attempts == ["::1", "100.1.2.3"]


def test_slow_hostname_candidates_leave_time_for_the_next_route(
    peer: Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = replace(peer, addresses=("studio.local", "100.1.2.3"))
    first_route = tuple(f"192.0.2.{index}" for index in range(1, 6))
    attempts: list[str] = []
    clock = 0.0

    def resolve(address: str, timeout: float) -> tuple[str, ...]:
        nonlocal clock
        if address == "studio.local":
            assert timeout >= 2.5
            clock += 2.5
            return first_route
        return (address,)

    def ssh(
        argv: Sequence[str], _data: bytes, deadline: float, *, now: Callable[[], float]
    ) -> _SshResult:
        nonlocal clock
        assert now() == clock
        address = argv[-2]
        attempts.append(address)
        assert deadline == 15
        if address in first_route:
            clock += 3
            if clock >= deadline:
                raise ExchangeError("timeout", "federation exchange timed out")
            return _SshResult(
                255,
                b"",
                f"ssh: connect to host {address} port 2022: Operation timed out\n".encode(),
            )
        clock += 6
        assert clock < deadline
        return _SshResult(0, encode_response("studio", {"roster": []}), b"")

    monkeypatch.setattr("callboard.transport._resolve", resolve)
    monkeypatch.setattr("callboard.transport._ssh", ssh)
    assert exchange(peer, "laptop", DIRECTORY, {}, now=lambda: clock) == {"roster": []}
    assert attempts == [first_route[0], "100.1.2.3"]


@pytest.mark.parametrize(
    "result",
    [
        _SshResult(255, b"", b"Host key verification failed.\n"),
        _SshResult(255, b"", b"remote-user@::1: Permission denied (publickey).\n"),
        _SshResult(
            255,
            b"",
            b"debug1: Connection established.\nssh: connect to host ::1 port 2022: Connection refused\n",
        ),
        _SshResult(1, b"", b"ssh: connect to host ::1 port 2022: Connection refused\n"),
        _SshResult(
            255,
            b"secret",
            b"ssh: connect to host ::1 port 2022: Connection refused\n",
        ),
    ],
)
def test_non_dial_ssh_failures_stop_without_revealing_remote_output(
    peer: Peer, result: _SshResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[str] = []

    def ssh(argv: Sequence[str], _data: bytes, _deadline: float, **_options: object) -> _SshResult:
        attempts.append(argv[-2])
        return result

    monkeypatch.setattr("callboard.transport._ssh", ssh)
    with pytest.raises(
        ExchangeError, match=r"^ssh did not complete the federation exchange$"
    ) as failure:
        exchange(peer, "laptop", DIRECTORY, {})
    assert failure.value.kind == "ssh"
    assert attempts == ["::1"]


def test_exhausted_addresses_report_a_dial_failure(
    peer: Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ssh(argv: Sequence[str], _data: bytes, _deadline: float, **_options: object) -> _SshResult:
        return _SshResult(
            255, b"", f"ssh: connect to host {argv[-2]} port 2022: No route to host\n".encode()
        )

    monkeypatch.setattr("callboard.transport._ssh", ssh)
    with pytest.raises(ExchangeError) as failure:
        exchange(peer, "laptop", DIRECTORY, {})
    assert failure.value.kind == "dial"


@pytest.mark.parametrize(
    ("result", "kind", "code"),
    [
        (b"not JSON", "protocol", "protocol"),
        (encode_response("some-other-peer", {}), "protocol", "protocol"),
        (
            encode_refusal("studio", "rejected", "unknown_recipient"),
            "rejected",
            "unknown_recipient",
        ),
        (encode_refusal("studio", "temporary", "store_busy"), "temporary", "store_busy"),
    ],
)
def test_protocol_failures_and_peer_refusals_stop_without_fallback(
    peer: Peer, result: bytes, kind: str, code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[str] = []

    def ssh(argv: Sequence[str], _data: bytes, _deadline: float, **_options: object) -> _SshResult:
        attempts.append(argv[-2])
        return _SshResult(0, result, b"")

    monkeypatch.setattr("callboard.transport._ssh", ssh)
    with pytest.raises(ExchangeError) as failure:
        exchange(peer, "laptop", DIRECTORY, {})
    assert (failure.value.kind, failure.value.code, attempts) == (kind, code, ["::1"])


@pytest.mark.parametrize(
    "data",
    [
        b'{"version":true,"machine":"laptop","operation":"directory","payload":{}}',
        b'{"version":1,"machine":"studio","operation":"directory","payload":{}}',
        b'{"version":1,"machine":"laptop","operation":"directory","payload":{},"path":"/tmp/elsewhere"}',
        b'{"version":1,"machine":"laptop","operation":"directory","payload":{"x":1,"x":2}}',
        b'{"version":1,"machine":"laptop","operation":"directory","payload":{"x":NaN}}',
        b'{"version":1,"machine":"laptop","operation":";echo","payload":{}}',
        b"\xff",
        b"[]",
        b"[" * 10_000 + b"]" * 10_000,
        b" " * (MAX_FRAME_BYTES + 1),
    ],
)
def test_request_must_be_one_valid_frame_bound_to_the_peer(data: bytes) -> None:
    with pytest.raises(ExchangeError) as failure:
        decode_request(data, "laptop")
    assert failure.value.kind == "protocol"


def test_two_requests_in_one_frame_are_refused() -> None:
    one = encode_request("laptop", DIRECTORY, {})
    with pytest.raises(ExchangeError, match="invalid federation JSON"):
        decode_request(one + one, "laptop")


def test_response_error_must_conform_to_the_envelope() -> None:
    data = b'{"version":1,"machine":"studio","status":[],"error":"some_error"}'
    with pytest.raises(ExchangeError, match="invalid federation response"):
        decode_response(data, "studio")


@pytest.mark.parametrize(
    "payload",
    [
        {"roster": [], "path": "/foreign/not-a-wire-field"},
        {"roster": {"handle": "alex", "kind": "agent"}},
        {"roster": ["alex"]},
        {"roster": [{"handle": "alex", "kind": "agent", "route": "session-id"}]},
        {"roster": [{"handle": "other/alex", "kind": "agent"}]},
        {"roster": [{"handle": "alex\n", "kind": "agent"}]},
        {"roster": [{"handle": "alex", "kind": "bot"}]},
        {"roster": [{"handle": "alex", "kind": ["agent"]}]},
        {"roster": [{"handle": "alex", "kind": "agent"}, {"handle": "alex", "kind": "human"}]},
        {"roster": [None] * (MAX_ROSTER_ENTRIES + 1)},
    ],
)
def test_roster_only_accepts_unique_local_handles_and_kind(payload: dict[str, object]) -> None:
    with pytest.raises(ExchangeError, match="directory"):
        decode_directory(payload)


def test_roster_crosses_wire_with_only_handle_and_kind() -> None:
    roster = (RosterEntry("agent-one", "agent"), RosterEntry("alex", "human"))
    data = encode_response("studio", directory_payload(roster))
    assert decode_directory(decode_response(data, "studio")) == roster


def test_directory_page_cursor_round_trips_and_bounds_a_maximum_size_roster_page() -> None:
    revision = "2" * 32
    roster = tuple(
        RosterEntry(f"{number:064d}", "human") for number in range(MAX_ROSTER_ENTRIES + 1)
    )
    wire = encode_response("studio", directory_page_payload(revision, roster))
    first = decode_directory_page(decode_response(wire, "studio"), None)
    assert first.roster == roster[:-1]
    cursor = first.next_cursor
    assert cursor is not None
    assert decode_directory_cursor(cursor.payload()) == DirectoryCursor(revision, roster[-2].handle)
    last = decode_directory_page(directory_page_payload(revision, roster[-1:]), cursor)
    assert (last.roster, last.next_cursor) == (roster[-1:], None)


@pytest.mark.parametrize(
    "payload",
    [
        {"after": "alex"},
        {"revision": "unknown", "after": "alex"},
        {"revision": "2" * 32, "after": "studio/alex"},
    ],
)
def test_directory_page_rejects_invalid_request_cursors(payload: dict[str, object]) -> None:
    with pytest.raises(ExchangeError) as failure:
        decode_directory_cursor(payload)
    assert (failure.value.kind, failure.value.code) == ("rejected", "invalid_request")


@pytest.mark.parametrize(
    "payload",
    [
        {"revision": "3" * 32, "roster": [{"handle": "b", "kind": "human"}], "more": False},
        {"revision": "2" * 32, "roster": [{"handle": "a", "kind": "human"}], "more": False},
        {"revision": "2" * 32, "roster": [{"handle": "b", "kind": "human"}], "more": True},
        {
            "revision": "2" * 32,
            "roster": [{"handle": "c", "kind": "human"}, {"handle": "b", "kind": "human"}],
            "more": False,
        },
    ],
)
def test_directory_page_must_extend_the_same_snapshot_in_key_order(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ExchangeError) as failure:
        decode_directory_page(payload, DirectoryCursor("2" * 32, "a"))
    assert failure.value.kind == "protocol"


def test_directory_export_fails_as_retryable_when_too_large() -> None:
    with pytest.raises(ExchangeError) as failure:
        directory_payload(
            [RosterEntry(str(number), "human") for number in range(MAX_ROSTER_ENTRIES + 1)]
        )
    assert (failure.value.kind, failure.value.code) == ("temporary", "roster_limit")


def test_outbound_frames_have_a_byte_limit() -> None:
    with pytest.raises(ExchangeError, match="exceeds the byte limit"):
        encode_request("laptop", DIRECTORY, {"text": "x" * MAX_FRAME_BYTES})


def test_ssh_pump_drains_stderr_while_the_child_reads_stdin() -> None:
    request = b"x" * (MAX_FRAME_BYTES // 2)
    program = "import sys; sys.stderr.buffer.write(b'y' * 20000); sys.stderr.flush(); sys.stdout.buffer.write(sys.stdin.buffer.read())"
    result = _ssh([sys.executable, "-c", program], request, time.monotonic() + 3)
    assert result == _SshResult(0, request, b"y" * 20_000)


@pytest.mark.parametrize(
    ("stream", "limit"),
    [
        ("stdout", MAX_FRAME_BYTES),
        ("stderr", MAX_DIAGNOSTICS_BYTES),
    ],
)
def test_ssh_output_has_separate_bounds(stream: str, limit: int) -> None:
    program = f"import sys; sys.{stream}.buffer.write(b'x' * {limit + 1})"
    with pytest.raises(ExchangeError, match="stream exceeds the byte limit"):
        _ssh([sys.executable, "-c", program], b"", time.monotonic() + 3)


def test_ssh_pump_kills_and_reaps_a_stalled_child(tmp_path: Path) -> None:
    started = tmp_path / "child-pid"
    tmp = tmp_path / "child-pid.tmp"
    program = (
        "import os, time; "
        f"fd = os.open({str(tmp)!r}, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); "
        "os.write(fd, str(os.getpid()).encode()); os.close(fd); "
        f"os.replace({str(tmp)!r}, {str(started)!r}); "
        "time.sleep(30)"
    )
    with pytest.raises(ExchangeError, match="timed out"):
        _ssh([sys.executable, "-S", "-c", program], b"x", time.monotonic() + 1)
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)


def test_command_launch_failure_is_an_ssh_error(tmp_path: Path) -> None:
    with pytest.raises(ExchangeError, match="cannot run ssh"):
        _ssh([str(tmp_path / "missing")], b"", time.monotonic() + 3)


def test_receiver_write_deadline_applies_to_a_stalled_reader() -> None:
    read_end, write_end = os.pipe()
    try:
        with pytest.raises(ExchangeError, match="timed out"):
            write_frame(write_end, b"x" * MAX_FRAME_BYTES, time.monotonic() + 0.05)
        assert os.get_blocking(write_end)
    finally:
        os.close(read_end)
        os.close(write_end)
