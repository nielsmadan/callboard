import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from callboard.bellhop_client import BellhopTimeout, Caller, Reply, caller_for
from callboard.cli import federation as cli
from callboard.config import Peer, load_config
from callboard.conversations import define_group
from callboard.federation import drain_peer, receive_direct
from callboard.federation_store import (
    EditRejection,
    defer_work,
    enqueue,
    enqueue_metadata,
    next_work,
    settle_work,
)
from callboard.federation_wire import DELIVER_DM, READ_ACK, Origin, accepted, decode_direct
from callboard.group_store import GroupInstance, add_instance
from callboard.group_wire import (
    GROUP_CHANGE,
    GROUP_EDIT,
    GROUP_LOOKUP,
    GROUP_MEMBERSHIP,
    GROUP_METADATA,
    GroupChange,
    GroupEdit,
    GroupKey,
    GroupMembership,
    GroupMetadata,
    decode_group,
    group_accepted,
)
from callboard.models import (
    DESCRIPTION_LIMIT,
    SCREENING_WARNING,
    NewGroup,
    Notification,
    RosterEntry,
    Runtime,
)
from callboard.paths import attachments_dir, config_path, store_path
from callboard.ping import Ring, Rung, ring_one, ring_remote_messages
from callboard.receipts import mark_read
from callboard.store import (
    connect,
    join_participant,
    open_store,
    peer_snapshot,
    pin_machine,
    pinned_machine,
    replace_peer_snapshot,
    write,
)
from callboard.transport import (
    DIRECTORY,
    DIRECTORY_PAGE,
    MAX_FRAME_BYTES,
    MAX_ROSTER_ENTRIES,
    SSH_COMMAND,
    ExchangeError,
    FailureKind,
    Request,
    decode_response,
    directory_page_payload,
    directory_payload,
    encode_request,
)
from helpers import CLOCK, Callboard, FakeBellhop, rows, seed

FIRST_ORIGIN = {"machine": "laptop", "id": "5f541a20118444ae9113e0dd53a34f88"}
SECOND_ORIGIN = {"machine": "laptop", "id": "e9ca9a2f22614a8c9a59f1186be45484"}


def _direct(
    *,
    origin: Mapping[str, str] = FIRST_ORIGIN,
    recipient: str = "studio/sam",
    ping: Notification = "none",
    parent: Mapping[str, str] | None = None,
) -> dict[str, object]:
    return {
        "origin": dict(origin),
        "sender": "laptop/alex",
        "recipient": recipient,
        "sender_kind": "human",
        "body": "hello over SSH",
        "parent": None if parent is None else dict(parent),
        "created_at": CLOCK,
        "ping": ping,
    }


def _config(machine: str, *peers: str, path: Path | None = None) -> Path:
    path = path or config_path(os.environ).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    headings = [f'[federation]\nmachine = "{machine}"']
    for peer in peers:
        headings.append(
            f'[federation.peers.{peer}]\nuser = "user"\naddresses = ["{peer}.local"]\nport = 22\n'
            f'identity_file = "/etc/keys/{peer}"\nknown_hosts_file = "/etc/pins/{peer}"'
        )
    path.write_text("\n\n".join(headings), encoding="utf-8")
    return path


def _receive(
    config: Path,
    store: Path,
    frame: bytes,
    *,
    original: str = SSH_COMMAND,
    peer: str = "laptop",
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "callboard",
            "federation",
            "receive",
            peer,
            "--config",
            str(config),
            "--store",
            str(store),
        ],
        input=frame,
        capture_output=True,
        env={**os.environ, "SSH_ORIGINAL_COMMAND": original, **(env or {})},
        timeout=5,
        check=False,
    )


def _accepted(store: Path, config: Path, payload: Mapping[str, object]) -> None:
    outcome = _receive(config, store, encode_request("laptop", DELIVER_DM, payload))
    assert (outcome.returncode, outcome.stderr) == (0, b"")
    assert decode_response(outcome.stdout, "studio") == {
        "operation": DELIVER_DM,
        "origin": payload["origin"],
        "recipient": payload["recipient"],
    }


def _refused(
    config: Path,
    store: Path,
    payload: Mapping[str, object],
    code: str,
    *,
    operation: str = DELIVER_DM,
    kind: str = "rejected",
) -> None:
    outcome = _receive(config, store, encode_request("laptop", operation, payload))
    assert (outcome.returncode, outcome.stderr) == (0, b"")
    with pytest.raises(ExchangeError) as failure:
        decode_response(outcome.stdout, "studio")
    assert (failure.value.kind, failure.value.code) == (kind, code)


def test_sync_refreshes_only_the_requested_configured_peer(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config("laptop", "studio", "shed")
    exchanges: list[tuple[str, str, str, Mapping[str, object]]] = []

    def exchange(
        peer: Peer, machine: str, operation: str, payload: Mapping[str, object], **_kwargs: object
    ) -> dict[str, object]:
        exchanges.append((peer.name, machine, operation, payload))
        return {"roster": [{"handle": "alex", "kind": "human"}]}

    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    result = cb("federation", "sync", "studio", "--json")
    assert (result.code, result.err) == (0, "")
    assert result.json()["peers"] == [
        {"peer": "studio", "last_refresh": CLOCK, "participants": 1, "status": "refreshed"}
    ]
    assert exchanges == [("studio", "laptop", DIRECTORY, {})]
    assert bellhop.calls() == []
    who = cb("who", "--json")
    assert who.json()["peers"] == [
        {"name": "shed", "last_refresh": None, "participants": []},
        {
            "name": "studio",
            "last_refresh": CLOCK,
            "participants": [{"handle": "studio/alex", "kind": "human"}],
        },
    ]


def test_sync_continues_to_other_peers_and_retains_an_unavailable_peers_roster(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config("laptop", "studio", "shed")
    previous = "2026-11-13T09:00:00Z"
    with closing(open_store(store_path(os.environ))) as conn:
        pin_machine(conn, "laptop")
        replace_peer_snapshot(conn, "shed", (RosterEntry("old", "human"),), previous)

    def exchange(peer: Peer, *_args: object, **_kwargs: object) -> dict[str, object]:
        if peer.name == "shed":
            raise ExchangeError("dial", "peer is unreachable")
        return {"roster": [{"handle": "new", "kind": "agent"}]}

    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    result = cb("federation", "sync", "--json")
    assert (result.code, result.err) == (1, "")
    assert result.json()["error"]["code"] == "federation_failed"
    assert result.json()["peers"] == [
        {
            "peer": "shed",
            "status": "failed",
            "error": {"kind": "dial", "code": "dial", "message": "peer is unreachable"},
        },
        {"peer": "studio", "status": "refreshed", "last_refresh": CLOCK, "participants": 1},
    ]
    assert bellhop.calls() == []
    assert cb("who", "--json").json()["peers"] == [
        {
            "name": "shed",
            "last_refresh": previous,
            "participants": [{"handle": "shed/old", "kind": "human"}],
        },
        {
            "name": "studio",
            "last_refresh": CLOCK,
            "participants": [{"handle": "studio/new", "kind": "agent"}],
        },
    ]


def test_manual_sync_preserves_a_newer_overlapping_refresh(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config("laptop", "studio")
    store = store_path(os.environ)
    refreshed_at = "2026-11-13T09:00:00Z"
    calls: list[str] = []

    def exchange(peer: Peer, *_args: object, **_kwargs: object) -> dict[str, object]:
        calls.append(peer.name)
        if len(calls) == 1:
            with closing(connect(store, busy_timeout=0.2)) as concurrent:
                snapshot = cli.refresh_peer(
                    concurrent, "laptop", peer, lambda: refreshed_at, store=store, send=exchange
                )
                assert snapshot.roster == (RosterEntry("new", "agent"),)
            return {"roster": [{"handle": "old", "kind": "human"}]}
        return {"roster": [{"handle": "new", "kind": "agent"}]}

    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    result = cb("federation", "sync", "studio", "--json")
    assert (result.code, result.err, calls) == (0, "", ["studio", "studio"])
    assert result.json()["peers"] == [
        {"peer": "studio", "last_refresh": refreshed_at, "participants": 1, "status": "refreshed"}
    ]
    assert cb("who", "--json").json()["peers"] == [
        {
            "name": "studio",
            "last_refresh": refreshed_at,
            "participants": [{"handle": "studio/new", "kind": "agent"}],
        },
    ]


def test_sync_restarts_a_large_directory_when_a_local_join_changes_its_revision(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _config("laptop", "studio")
    remote_root = tmp_path.resolve() / "studio"
    remote_config = _config("studio", "laptop", path=remote_root / "config.toml")
    remote_store = remote_root / "data" / "callboard.sqlite"
    retained = tuple(
        RosterEntry(f"agent-{index:04}", "agent") for index in range(MAX_ROSTER_ENTRIES + 1)
    )
    with closing(open_store(remote_store)) as conn:
        for entry in retained:
            join_participant(conn, entry.handle, entry.kind, "same-route", CLOCK)
    local_store = store_path(os.environ)
    with closing(open_store(local_store)) as conn:
        old = replace_peer_snapshot(
            conn, "studio", (RosterEntry("stale", "human"),), "old", machine="laptop"
        )
    requested: list[tuple[str, Mapping[str, object]]] = []
    joined = RosterEntry("a-first", "human")

    def exchange(
        peer: Peer, machine: str, operation: str, payload: Mapping[str, object], **_kwargs: object
    ) -> dict[str, object]:
        requested.append((operation, payload))
        with closing(open_store(local_store)) as conn:
            assert peer_snapshot(conn, peer.name) == old
        result = _receive(remote_config, remote_store, encode_request(machine, operation, payload))
        assert (result.returncode, result.stderr) == (0, b"")
        if len(requested) == 1:
            with closing(open_store(remote_store)) as conn:
                assert pinned_machine(conn) is None
        decoded = decode_response(result.stdout, peer.name)
        if len(requested) == 2:
            assert decoded["more"] is True
            with closing(open_store(remote_store)) as conn:
                assert pinned_machine(conn) == "studio"
                join_participant(conn, joined.handle, joined.kind, None, CLOCK)
        if len(requested) == 5:
            with closing(open_store(remote_store)) as conn:
                join_participant(conn, retained[0].handle, retained[0].kind, "new-route", CLOCK)
        return decoded

    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    failed = cb("federation", "sync", "studio", "--json")
    assert (failed.code, failed.json()["peers"][0]["error"]["code"]) == (1, "roster_changed")
    with closing(open_store(local_store)) as conn:
        assert peer_snapshot(conn, "studio") == old

    synced = cb("federation", "sync", "studio", "--json")
    assert (synced.code, synced.json()["peers"][0]["participants"]) == (0, len(retained) + 1)
    assert [operation for operation, _ in requested] == [
        DIRECTORY,
        DIRECTORY_PAGE,
        DIRECTORY_PAGE,
    ] * 2
    assert requested[2][1]["after"] == retained[-2].handle
    assert requested[5][1]["after"] == retained[-3].handle
    assert requested[2][1]["revision"] != requested[5][1]["revision"]
    with closing(open_store(local_store)) as conn:
        assert peer_snapshot(conn, "studio").roster == (joined, *retained)


@pytest.mark.parametrize("extra", [0, 1])
def test_sync_applies_the_full_directory_or_retains_the_previous_cache_at_the_limit(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch, extra: int
) -> None:
    _config("laptop", "studio")
    store = store_path(os.environ)
    with closing(open_store(store)) as conn:
        old = replace_peer_snapshot(
            conn, "studio", (RosterEntry("stale", "human"),), "old", machine="laptop"
        )
    limit = cli.MAX_CACHED_ROSTER_ENTRIES
    roster = tuple(RosterEntry(f"agent-{index:05}", "agent") for index in range(limit + extra))
    requested: list[Mapping[str, object]] = []

    def exchange(
        _peer: Peer, _machine: str, operation: str, payload: Mapping[str, object], **_kwargs: object
    ) -> dict[str, object]:
        if operation == DIRECTORY:
            return directory_payload(roster)
        assert operation == DIRECTORY_PAGE
        start = len(requested) * MAX_ROSTER_ENTRIES
        assert payload.get("after") == (roster[start - 1].handle if start else None)
        requested.append(payload)
        return directory_page_payload("a" * 32, roster[start : start + MAX_ROSTER_ENTRIES + 1])

    monkeypatch.setattr(cli, "exchange", exchange)
    synced = cb("federation", "sync", "studio", "--json")
    assert len(requested) == limit // MAX_ROSTER_ENTRIES
    with closing(open_store(store)) as conn:
        snapshot = peer_snapshot(conn, "studio")
    result = synced.json()["peers"][0]
    if extra:
        assert (synced.code, result["error"]["kind"], result["error"]["code"]) == (
            1,
            "temporary",
            "roster_limit",
        )
        assert snapshot == old
    else:
        assert (synced.code, result["participants"]) == (0, limit)
        assert (snapshot.last_refresh, snapshot.roster) == (CLOCK, roster)


def test_directory_cache_additions_require_disk_headroom(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config("laptop", "studio")
    store = store_path(os.environ)
    sam = RosterEntry("sam", "agent")
    with closing(open_store(store)) as conn:
        old = replace_peer_snapshot(
            conn, "studio", (sam, RosterEntry("stale", "human")), "old", machine="laptop"
        )
    filesystem = os.statvfs(store)
    monkeypatch.setattr(
        cli, "MIN_INTAKE_DISK_BYTES", (filesystem.f_blocks + 1) * filesystem.f_frsize
    )
    roster: tuple[RosterEntry, ...] = (RosterEntry("new", "agent"), sam)

    def exchange(*_args: object, **_kwargs: object) -> dict[str, object]:
        return directory_payload(roster)

    monkeypatch.setattr(cli, "exchange", exchange)
    refused = cb("federation", "sync", "studio", "--json")
    error = refused.json()["peers"][0]["error"]
    assert (refused.code, error["kind"], error["code"]) == (1, "temporary", "roster_capacity")
    with closing(open_store(store)) as conn:
        assert peer_snapshot(conn, "studio") == old

    roster = (RosterEntry("sam", "human"),)
    assert cb("federation", "sync", "studio").code == 0
    with closing(open_store(store)) as conn:
        snapshot = peer_snapshot(conn, "studio")
        assert (snapshot.last_refresh, snapshot.roster) == (CLOCK, roster)


def test_directory_pages_share_one_network_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config("laptop", "studio")
    federation = load_config(config).federation
    assert federation is not None
    (peer,) = federation.peers
    current_time = 0.0
    timeouts: list[float] = []
    revision = "2" * 32
    roster = tuple(
        RosterEntry(f"agent-{number:04}", "agent") for number in range(MAX_ROSTER_ENTRIES + 1)
    )

    def now() -> float:
        return current_time

    def send(
        _peer: Peer,
        _machine: str,
        operation: str,
        payload: Mapping[str, object],
        *,
        timeout: float = 15.0,
    ) -> dict[str, object]:
        nonlocal current_time
        timeouts.append(timeout)
        if operation == DIRECTORY:
            current_time += 12
            raise ExchangeError(
                "temporary", "peer directory exceeds the entry limit", code="roster_limit"
            )
        if not payload:
            current_time += 14
            return directory_page_payload(revision, roster)
        current_time += timeout
        return directory_page_payload(revision, roster[-1:])

    monkeypatch.setattr(cli, "time", type("Clock", (), {"monotonic": now}))
    store = tmp_path / "local" / "callboard.sqlite"
    with closing(open_store(store)) as conn:
        with pytest.raises(ExchangeError) as failure:
            cli.refresh_peer(conn, "laptop", peer, lambda: CLOCK, store=store, send=send)
        assert (failure.value.kind, failure.value.code) == ("timeout", "roster_timeout")
        assert timeouts == [15.0, 15.0, 4.0]
        assert pinned_machine(conn) is None
        assert peer_snapshot(conn, "studio").last_refresh is None


def test_sync_reports_a_missing_federation_config(cb: Callboard) -> None:
    result = cb("federation", "sync", "--json")
    assert result.code == 2
    assert result.json()["error"]["code"] == "invalid_config"


def test_sync_can_report_an_empty_peer_list(cb: Callboard) -> None:
    _config("laptop")
    result = cb("federation", "sync")
    assert (result.code, result.out) == (0, "no federation peers configured\n")


def test_sync_rejects_an_unknown_peer_and_as_flag(cb: Callboard) -> None:
    _config("laptop", "studio")
    unknown = cb("federation", "sync", "shed", "--json")
    invalid = cb("federation", "sync", "shed/alex", "--json")
    override = cb("--as", "alex", "federation", "sync", "--json")
    assert (unknown.code, unknown.json()["error"]) == (
        3,
        {"code": "unknown_handle", "message": "unknown federation peer"},
    )
    assert (invalid.code, invalid.json()["error"]) == (
        2,
        {"code": "usage", "message": "invalid federation peer name"},
    )
    assert (override.code, override.json()["error"]["message"]) == (
        2,
        "federation does not take --as",
    )


@pytest.mark.parametrize(
    "argv",
    [
        ("--as", "", "federation", "sync"),
        ("federation", "--as", "alex", "sync"),
        ("federation", "sync", "--as", "alex"),
        ("federation", "service", "launchd", "--program=/x", "--bellhop=/x", "--as", "alex"),
        ("federation", "receive", "peer", "--config=/x", "--store=/x", "--as", "alex"),
        ("federation", "authorized-key", "peer", "--public-key=/x", "--program=/x", "--as=x"),
    ],
)
def test_federation_refuses_as_in_any_position(cb: Callboard, argv: tuple[str, ...]) -> None:
    assert cb(*argv) == (2, "", "callboard: federation does not take --as\n")


def test_federation_worker_refuses_as_with_the_time(cb: Callboard) -> None:
    argv = ("federation", "worker", "--config=/x", "--store=/x", "--bellhop=/x", "--as", "alex")
    assert cb(*argv) == (2, "", f"callboard: {CLOCK} federation does not take --as\n")


def test_receiver_reads_only_own_roster_from_the_explicit_store(
    tmp_path: Path, bellhop: FakeBellhop
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("alex", None), ("tester", "private-local-route"))
    other_data = tmp_path / "unused-home"
    with closing(open_store(store)) as conn:
        pin_machine(conn, "studio")
        replace_peer_snapshot(conn, "shed", (RosterEntry("sam", "human"),), CLOCK)
        result = _receive(
            config,
            store,
            encode_request("laptop", DIRECTORY, {}),
            env={
                "XDG_DATA_HOME": str(other_data),
                "XDG_CONFIG_HOME": str(other_data),
                "CALLBOARD_AS": "other",
            },
        )
    assert (result.returncode, result.stderr) == (0, b"")
    assert decode_response(result.stdout, "studio") == {
        "roster": [{"handle": "alex", "kind": "human"}, {"handle": "tester", "kind": "agent"}]
    }
    assert list(other_data.glob("**/*")) == []
    assert bellhop.calls() == []


@pytest.mark.parametrize(
    ("peer", "original"),
    [
        ("revoked", SSH_COMMAND),
        ("laptop", "not-the-exchange-marker"),
        ("laptop", SSH_COMMAND + " "),
    ],
)
def test_receiver_declines_unknown_peers_and_remote_command_overrides(
    peer: str, original: str
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    result = _receive(
        config, store, encode_request("laptop", DIRECTORY, {}), original=original, peer=peer
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        1,
        b"",
        b"callboard: federation request refused\n",
    )
    assert list(store.parent.glob("*")) == []


@pytest.mark.parametrize(
    ("frame", "code"),
    [
        (encode_request("shed", DIRECTORY, {}), "invalid_request"),
        (encode_request("laptop", "read", {}), "unsupported_operation"),
        (
            encode_request("laptop", DIRECTORY, {"store": "/foreign/other.sqlite"}),
            "invalid_request",
        ),
    ],
)
def test_receive_rejects_invalid_capabilities_before_accessing_the_store(
    frame: bytes, code: str
) -> None:
    config = _config("studio", "laptop", "shed")
    store = store_path(os.environ).resolve()
    result = _receive(config, store, frame)
    assert (result.returncode, result.stderr) == (0, b"")
    with pytest.raises(ExchangeError) as failure:
        decode_response(result.stdout, "studio")
    assert (failure.value.kind, failure.value.code) == ("rejected", code)
    assert list(store.parent.glob("*")) == []


def test_receive_stops_before_store_access_on_an_oversized_input() -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    result = _receive(config, store, b"x" * (MAX_FRAME_BYTES + 1))
    assert (result.returncode, result.stdout, result.stderr) == (
        1,
        b"",
        b"callboard: federation exchange did not complete\n",
    )
    assert list(store.parent.glob("*")) == []


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_receiver_leaves_linked_sqlite_paths_untouched(tmp_path: Path, suffix: str) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    store.parent.mkdir(parents=True, mode=0o700)
    target = tmp_path / "outside"
    target.write_bytes(b"external file")
    target.chmod(0o644)
    entry = store.with_name(store.name + suffix)
    entry.symlink_to(target)
    result = _receive(config, store, encode_request("laptop", DIRECTORY, {}))
    assert (result.returncode, result.stderr) == (0, b"")
    assert json.loads(result.stdout) == {
        "version": 1,
        "machine": "studio",
        "status": "temporary",
        "error": "store_unavailable",
    }
    assert (entry.readlink(), target.read_bytes(), stat.S_IMODE(target.stat().st_mode)) == (
        target,
        b"external file",
        0o644,
    )


def test_receiver_does_not_chmod_a_hard_linked_database(tmp_path: Path) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    store.parent.mkdir(parents=True, mode=0o700)
    target = tmp_path / "outside"
    target.write_bytes(b"external file")
    target.chmod(0o644)
    os.link(target, store)
    result = _receive(config, store, encode_request("laptop", DIRECTORY, {}))
    assert json.loads(result.stdout)["error"] == "store_unavailable"
    assert (target.read_bytes(), stat.S_IMODE(target.stat().st_mode)) == (b"external file", 0o644)


def test_receiver_refuses_a_symlinked_store_directory(tmp_path: Path) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    store.parent.parent.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    store.parent.symlink_to(outside, target_is_directory=True)
    result = _receive(config, store, encode_request("laptop", DIRECTORY, {}))
    assert json.loads(result.stdout)["error"] == "store_unavailable"
    assert (list(outside.iterdir()), stat.S_IMODE(outside.stat().st_mode)) == ([], 0o755)


def test_receiver_does_not_read_a_symlinked_config(tmp_path: Path) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    outside = tmp_path.resolve() / "config-outside.toml"
    config.rename(outside)
    config.symlink_to(outside)
    result = _receive(config, store, encode_request("laptop", DIRECTORY, {}))
    assert (result.returncode, result.stdout, result.stderr) == (
        1,
        b"",
        b"callboard: federation request refused\n",
    )


def test_receiver_reports_corrupt_store_metadata_as_a_temporary_error() -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    with closing(open_store(store)) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(store),))
    result = _receive(config, store, encode_request("laptop", DIRECTORY, {}))
    assert (result.returncode, result.stderr) == (0, b"")
    assert json.loads(result.stdout) == {
        "version": 1,
        "machine": "studio",
        "status": "temporary",
        "error": "store_unavailable",
    }


@pytest.mark.parametrize(
    "change",
    [
        {"sender": "shed/alex"},
        {"recipient": "laptop/sam"},
        {"origin": {"machine": "studio", "id": FIRST_ORIGIN["id"]}},
        {"parent": {"machine": "shed", "id": FIRST_ORIGIN["id"]}},
        {"parent": FIRST_ORIGIN},
        {"created_at": "2026-02-30T07:00:00Z"},
        {"body": "\ud800"},
        {"body": "  "},
        {"ping": "wake"},
        {"route": "private-route"},
        {"command": "anything"},
    ],
)
def test_invalid_dm_envelopes_are_rejected_before_store_access(change: dict[str, object]) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    _refused(config, store, _direct() | change, "invalid_request")
    assert not store.exists()


def test_unknown_local_recipient_creates_no_chat_or_sender_shadow() -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("alex", None))
    _refused(config, store, _direct(), "unknown_recipient")
    assert rows("SELECT handle FROM participants ORDER BY handle") == [("alex",)]
    assert rows("SELECT id FROM conversations") == []


@dataclass(frozen=True)
class ReceiverScorer:
    helper: Path
    capture: Path

    def enable(self, config: Path) -> None:
        with config.open("a", encoding="utf-8") as destination:
            destination.write(
                '\n[security]\nenabled = true\nmode = "llm"\nmodel = "test/receiver"\n'
                f"helper = {json.dumps(str(self.helper))}\n"
            )

    def calls(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.capture.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def receiver_scorer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReceiverScorer:
    helper = tmp_path / "receiver-scorer"
    capture = tmp_path / "receiver-scored.jsonl"
    capture.touch()
    helper.write_text(
        f"#!{sys.executable}\n"
        """
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

request = json.load(sys.stdin)
with closing(sqlite3.connect(os.environ['RECEIVER_STORE'], timeout=0.25)) as conn:
    conn.execute('BEGIN IMMEDIATE')
    conn.rollback()
with Path(os.environ['RECEIVER_CAPTURE']).open('a') as capture:
    capture.write(json.dumps({'model': request['model'], **request['content']}) + '\\n')
if os.environ.get('RECEIVER_FAIL'):
    print(request['content']['body'], file=sys.stderr)
    print(request['content']['body'])
else:
    print(json.dumps({
        'version': 1,
        'model': 'test/receiver',
        'scores': {
            'authority_impersonation': float(os.environ['RECEIVER_SCORE']),
            'private_data_request': 0.0,
            'instruction_subversion': 0.0,
        },
        'usage': None,
    }))
""",
        encoding="utf-8",
    )
    helper.chmod(0o700)
    monkeypatch.setenv("RECEIVER_STORE", str(store_path(os.environ).resolve()))
    monkeypatch.setenv("RECEIVER_CAPTURE", str(capture))
    monkeypatch.setenv("RECEIVER_SCORE", "0.7")
    return ReceiverScorer(helper, capture)


def test_receiver_screens_with_the_explicit_config_and_persists_one_flag(
    cb: Callboard, bellhop: FakeBellhop, tmp_path: Path, receiver_scorer: ReceiverScorer
) -> None:
    config = _config("studio", "laptop", path=tmp_path / "ssh.toml")
    _config("studio", "laptop")
    receiver_scorer.enable(config)
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    bellhop.replay("send", "send-confirmed.json")
    body = "A synthetic remote message\n"
    payload = _direct(ping="idle") | {"body": body}
    _accepted(store, config, payload)
    _accepted(store, config, payload)
    assert receiver_scorer.calls() == [
        {"model": "test/receiver", "subject": None, "body": body, "filenames": []}
    ]
    [(message_id,)] = rows("SELECT id FROM messages WHERE body = ? AND flagged = 1", body)
    [audit] = cb("admin", "audit", "--json").json()["events"]
    assert (audit["message_id"], audit["action"], audit["recipients"]) == (
        message_id,
        "flag",
        ["sam"],
    )
    assert rows("SELECT intake_count FROM federation_capacity") == [(1,)]
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 1
    [call] = _bellhop_send_calls(bellhop)
    assert SCREENING_WARNING in str(call["stdin"])
    assert body.strip() not in str(call["stdin"])


def test_receiver_caches_only_the_identical_permanent_refusal(
    cb: Callboard, receiver_scorer: ReceiverScorer, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config("studio", "laptop")
    receiver_scorer.enable(config)
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    monkeypatch.setenv("RECEIVER_SCORE", "0.92")
    payload = _direct()
    _refused(config, store, payload, "screening_rejected")
    assert rows("SELECT handle FROM participants") == [("sam",)]
    assert rows("SELECT id FROM messages") == []
    assert rows("SELECT recipient FROM receipts") == []
    monkeypatch.setenv("RECEIVER_SCORE", "0.1")
    _refused(config, store, payload, "screening_rejected")
    _accepted(store, config, payload | {"body": "Corrected content"})
    assert [call["body"] for call in receiver_scorer.calls()] == [
        payload["body"],
        "Corrected content",
    ]
    audit_json = cb("admin", "audit", "--json")
    [audit] = audit_json.json()["events"]
    assert (audit["action"], audit["sender"], audit["recipients"], audit["message_id"]) == (
        "reject",
        "laptop/alex",
        ["sam"],
        None,
    )
    assert str(payload["body"]) not in audit_json.out


def test_receiver_only_screens_eligible_messages_and_retries_checker_errors(
    receiver_scorer: ReceiverScorer, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config("studio", "laptop")
    receiver_scorer.enable(config)
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    _refused(config, store, _direct(recipient="studio/nobody"), "unknown_recipient")
    _refused(
        config,
        store,
        _direct(origin=SECOND_ORIGIN, parent=FIRST_ORIGIN),
        "missing_parent",
        kind="temporary",
    )
    assert receiver_scorer.calls() == []
    with monkeypatch.context() as broken:
        broken.setenv("RECEIVER_FAIL", "1")
        _refused(config, store, _direct(), "screening_unavailable", kind="temporary")
    assert rows("SELECT action, error_code, recipients FROM screening_audit") == [
        ("error", "screening_unavailable", '["sam"]')
    ]
    assert rows("SELECT id FROM messages") == []
    _accepted(store, config, _direct())
    assert [call["body"] for call in receiver_scorer.calls()] == [_direct()["body"]] * 2
    assert rows("SELECT action FROM screening_audit ORDER BY seq") == [("error",), ("flag",)]


def test_known_inbound_direct_replay_crosses_redaction(
    cb: Callboard,
) -> None:
    config_path_ = _receiver_config()
    config = load_config(config_path_)
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    payload = _direct()
    payload["body"] = "synthetic-redaction-canary"
    _accepted(store, config_path_, payload)
    [(message_id,)] = rows("SELECT id FROM messages")
    applied = cb("admin", "redact", message_id, "--apply", "--acknowledge-maintenance", "--json")
    assert applied.json()["applied"] is True
    assert applied.json()["peer_locations"] == ["laptop"]
    assert "synthetic-redaction-canary" not in applied.out + applied.err
    runtime = Runtime(os.environ, lambda: CLOCK, lambda: "deadbeef0001", lambda: "")
    frame = encode_request("laptop", DELIVER_DM, payload)
    assert decode_response(
        cli._reply(frame, "laptop", config, store, runtime), "studio"
    ) == accepted(Request(DELIVER_DM, payload))
    assert rows("SELECT body FROM messages") == [("[redacted]",)]
    assert rows("SELECT count(*) FROM federation_outbox") == [(0,)]


def test_redaction_does_not_echo_body_when_it_equals_a_peer_name(cb: Callboard) -> None:
    config = _receiver_config()
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    payload = _direct()
    payload["body"] = "laptop"
    _accepted(store, config, payload)
    [(message_id,)] = rows("SELECT id FROM messages")
    result = cb("admin", "redact", message_id, "--apply", "--acknowledge-maintenance", "--json")
    assert result.code == 1
    assert result.json()["applied"] is True
    assert result.json()["peer_locations"] == []
    assert result.json()["peer_locations_unknown"] >= 1
    assert "laptop" not in result.out + result.err
    repeated = cb("admin", "redact", message_id, "--apply", "--acknowledge-maintenance")
    assert "peer locations none recorded (incomplete)" in repeated.err
    assert "laptop" not in repeated.out + repeated.err


def test_concurrent_replay_is_one_message_and_conflicting_reuse_is_rejected(cb: Callboard) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    payload = _direct()
    with ThreadPoolExecutor(max_workers=2) as pool:
        original = pool.submit(_accepted, store, config, payload)
        replay = pool.submit(_accepted, store, config, payload)
        original.result()
        replay.result()
    _refused(config, store, payload | {"body": "a different body"}, "id_conflict")
    history = cb("--as", "sam", "history", "@laptop/alex", "--json")
    assert history.code == 0
    assert [(item["body"], item["sender"]) for item in history.json()["messages"]] == [
        ("hello over SSH", "laptop/alex"),
    ]
    who = cb("--as", "sam", "who", "--json").json()
    assert who["peers"] == [{"name": "laptop", "last_refresh": None, "participants": []}]


def test_reply_waits_for_parent_and_resolves_only_within_its_pair(cb: Callboard) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", None), ("rita", None))
    child = _direct(origin=SECOND_ORIGIN, parent=FIRST_ORIGIN)
    _refused(config, store, child, "missing_parent", kind="temporary")
    assert rows("SELECT id FROM conversations") == []
    _accepted(store, config, _direct())
    _refused(config, store, child | {"recipient": "studio/rita"}, "invalid_parent")
    _accepted(store, config, child)
    (root,) = cb("--as", "sam", "history", "@laptop/alex", "--json").json()["messages"]
    thread = cb("--as", "sam", "thread", root["id"], "--json").json()["messages"]
    first, second = thread
    assert (first["parent_id"], second["parent_id"]) == (None, first["id"])
    assert second["thread_id"] == first["id"]
    assert cb("--as", "rita", "history", "@laptop/alex", "--json").code == 3


def test_a_federated_direct_reply_skips_a_recipient_who_unfollowed(cb: Callboard) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    _accepted(store, config, _direct())
    _accepted(store, config, _direct(origin=SECOND_ORIGIN, parent=FIRST_ORIGIN))
    (root,) = cb("--as", "sam", "history", "@laptop/alex", "--json").json()["messages"]
    receipts = "SELECT m.body FROM receipts AS r JOIN messages AS m ON m.id = r.message_id"
    assert rows(receipts + " WHERE r.recipient = 'sam' ORDER BY m.seq") == [
        ("hello over SSH",),
        ("hello over SSH",),
    ]
    assert cb("--as", "sam", "thread", root["id"], "--unfollow").code == 0
    third = {"machine": "laptop", "id": "0c3d7f1e2b4a4f6e8d9c0b1a2f3e4d5c"}
    _accepted(store, config, _direct(origin=third, parent=SECOND_ORIGIN))
    thread = cb("--as", "sam", "thread", root["id"], "--peek", "--json").json()["messages"]
    assert [item.get("thread_id") for item in thread] == [None, root["id"], root["id"]]
    assert rows(receipts + " WHERE r.recipient = 'sam'") == [
        ("hello over SSH",),
        ("hello over SSH",),
    ]


def test_failed_receiver_write_never_acknowledges_or_leaves_partial_effects(
    cb: Callboard,
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    with closing(open_store(store)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_origin BEFORE INSERT ON message_origins "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        _refused(config, store, _direct(), "store_unavailable", kind="temporary")
        assert rows("SELECT handle FROM participants ORDER BY handle") == [("sam",)]
        assert rows("SELECT id FROM messages") == []
        assert pinned_machine(conn) is None
        conn.execute("DROP TRIGGER reject_origin")
    _accepted(store, config, _direct())
    assert cb("--as", "sam", "inbox").out == "@laptop/alex  1 unread\n"


def test_a_receiver_refusal_allows_correcting_the_machine_before_its_first_message(
    cb: Callboard,
) -> None:
    config = _config("stduio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    for operation, payload, error in (
        (DELIVER_DM, _direct(recipient="stduio/missing"), "unknown_recipient"),
        (GROUP_LOOKUP, {"name": "missing"}, "group_closed"),
    ):
        result = _receive(config, store, encode_request("laptop", operation, payload))
        assert (result.returncode, result.stderr) == (0, b"")
        with pytest.raises(ExchangeError) as refused:
            decode_response(result.stdout, "stduio")
        assert (refused.value.kind, refused.value.code) == ("rejected", error)

    _accepted(store, _config("studio", "laptop"), _direct())
    with closing(open_store(store)) as conn:
        assert pinned_machine(conn) == "studio"
    assert cb("--as", "sam", "dm", "laptop/alex", "reply").code == 0


def _paired_sender(*, peers: tuple[str, ...] = ("studio",)) -> Path:
    config = _config("laptop", *peers)
    seed(("alex", None))
    with closing(open_store(store_path(os.environ))) as conn:
        pin_machine(conn, "laptop")
        replace_peer_snapshot(conn, "studio", (RosterEntry("sam", "agent"),), CLOCK)
    return config


@pytest.mark.parametrize(
    ("kind", "fail_first_page", "revoke"),
    [
        ("timeout", False, False),
        ("timeout", False, True),
        ("timeout", True, False),
        ("ssh", False, False),
        ("protocol", False, False),
    ],
)
def test_sync_can_drain_an_outbox_after_the_directory_budget_expires(
    cb: Callboard,
    monkeypatch: pytest.MonkeyPatch,
    kind: FailureKind,
    fail_first_page: bool,
    revoke: bool,
) -> None:
    config = _paired_sender()
    store = store_path(os.environ)
    with closing(open_store(store)) as conn:
        old = peer_snapshot(conn, "studio")
    sent = cb("--as", "alex", "dm", "studio/sam", "hi", "--no-ping", "--json")
    assert sent.code == 0
    message = sent.json()["message"]["id"]
    roster = tuple(
        RosterEntry(f"agent-{index:05}", "agent") for index in range(MAX_ROSTER_ENTRIES + 1)
    )
    instant = 0.0
    attempts: list[tuple[str, float]] = []

    def clock() -> float:
        return instant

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
        attempts.append((operation, timeout))
        if operation == DIRECTORY:
            instant += 11
            return directory_payload(roster)
        if operation == DIRECTORY_PAGE:
            if not payload and not fail_first_page:
                instant += 11
                return directory_page_payload("a" * 32, roster)
            instant += timeout
            if revoke:
                _config("laptop", path=config)
            raise ExchangeError(kind, "directory exchange did not complete")
        assert operation == DELIVER_DM
        return accepted(Request(operation, dict(payload)))

    monkeypatch.setattr(cli, "time", type("Clock", (), {"monotonic": clock}))
    monkeypatch.setattr(cli, "exchange", exchange)
    sync = cb("federation", "sync", "studio", "--json")
    (result,) = sync.json()["peers"]
    budget_expired = kind == "timeout" and not fail_first_page
    code = "roster_timeout" if budget_expired else kind
    assert (sync.code, result["status"], result["error"]["kind"], result["error"]["code"]) == (
        1,
        "failed",
        kind,
        code,
    )
    expected_attempts = [(DIRECTORY, 15.0), (DIRECTORY_PAGE, 15.0)]
    if not fail_first_page:
        expected_attempts.append((DIRECTORY_PAGE, 8.0))
    delivered = budget_expired and not revoke
    if delivered:
        expected_attempts.append((DELIVER_DM, 15.0))
    assert attempts == expected_attempts
    outbox = result["outbox"]
    assert (outbox["completed"], outbox["queued"]) == (int(delivered), int(not delivered))
    if revoke:
        assert outbox["error"]["message"] == "peer configuration changed"
    receipt = cb("--as", "alex", "receipts", message, "--json").json()["receipts"][0]
    assert receipt["delivery"]["state"] == ("received" if delivered else "queued")
    with closing(open_store(store)) as conn:
        assert peer_snapshot(conn, "studio") == old


def test_rejected_dm_and_group_lookup_allow_correcting_the_machine_before_use(
    cb: Callboard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config("lapotp", "studio")
    seed(("alex", None))
    missing = cb("--as", "alex", "dm", "studio/sam", "hi", "--json")
    assert (missing.code, missing.json()["error"]["code"]) == (3, "unknown_handle")

    def lookup(
        _peer: Peer, machine: str, operation: str, payload: Mapping[str, object]
    ) -> dict[str, object]:
        assert (operation, payload) == (GROUP_LOOKUP, {"name": "ops"})
        if machine == "lapotp":
            raise ExchangeError("rejected", "group closed", code="group_closed")
        return {"home": "studio", "name": "ops", "version": 1, "id": "1" * 32}

    monkeypatch.setattr("callboard.cli.chat.exchange", lookup)
    before = cb("--as", "alex", "group", "join", "studio/ops", "--json")
    assert (before.code, before.json()["error"]["code"]) == (1, "group_closed")
    _config("laptop", "studio")
    queued = cb("--as", "alex", "group", "join", "studio/ops", "--json")
    assert (queued.code, queued.json()["queued"]) == (0, True)
    with closing(open_store(store_path(os.environ))) as conn:
        assert pinned_machine(conn) == "laptop"


def test_remote_dm_queues_without_ringing_and_renders_delivery(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    _paired_sender()
    result = cb("--as", "alex", "dm", "@studio/sam", "hi", "--now")
    assert result == (0, "queued cb_000000000001 to @studio/sam\n", "")
    receipts = cb("--as", "alex", "receipts", "cb_000000000001", "--json").json()["receipts"]
    assert receipts == [
        {
            "recipient": "studio/sam",
            "ping": "none",
            "ping_state": None,
            "bellhop_id": None,
            "inline": False,
            "read_at": None,
            "delivery": {"state": "queued", "error": None},
        },
    ]
    text = cb("--as", "alex", "receipts", "cb_000000000001")
    assert text.out.splitlines()[0].split() == ["recipient", "ping", "state", "read", "delivery"]
    assert text.out.splitlines()[1].split() == ["studio/sam", "none", "-", "-", "queued"]
    assert bellhop.calls() == []


def test_remote_targets_and_unsupported_data_are_checked_without_copying(
    cb: Callboard, tmp_path: Path
) -> None:
    _paired_sender()
    path = tmp_path / "file"
    path.write_bytes(b"file")
    attached = cb("--as", "alex", "dm", "studio/sam", "hi", "--attach", str(path), "--json")
    mailed = cb(
        "--as",
        "alex",
        "mail",
        "send",
        "--to",
        "studio/sam",
        "--subject",
        "test",
        "hi",
        "--attach",
        str(path),
        "--json",
    )
    unknown_handle = cb("--as", "alex", "dm", "studio/unknown", "hi", "--json")
    _config("laptop")
    revoked = cb("--as", "alex", "dm", "studio/sam", "hi", "--json")
    assert (attached.code, mailed.code, unknown_handle.code, revoked.code) == (2, 2, 3, 3)
    assert (
        attached.json()["error"]["message"]
        == "federated direct messages do not support attachments"
    )
    assert revoked.json()["error"]["message"] == "unknown federation peer 'studio'"
    assert not attachments_dir(os.environ).exists()
    assert rows("SELECT id FROM messages") == []


def test_wire_limit_counts_json_escaping_before_queuing(cb: Callboard) -> None:
    _paired_sender()
    body = "\N{GRINNING FACE}" * (MAX_FRAME_BYTES // 8)
    result = cb("--as", "alex", "dm", "studio/sam", "--json", stdin=body)
    assert result.code == 2
    assert result.json()["error"]["message"] == "direct message exceeds the federation byte limit"
    assert rows("SELECT id FROM conversations") == []
    assert cb("--as", "alex", "dm", "studio/sam", "next").code == 0


@pytest.mark.parametrize("fault", ["timeout", "protocol"])
def test_unverified_ack_retries_the_same_durable_event(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    _paired_sender()
    remote_root = tmp_path.resolve() / "studio"
    remote_config = _config("studio", "laptop", path=remote_root / "config.toml")
    remote_store = remote_root / "data" / "callboard.sqlite"
    with closing(open_store(remote_store)) as conn:
        join_participant(conn, "sam", "human", None, CLOCK)
    attempts: list[Mapping[str, object]] = []

    def exchange(
        peer: Peer, machine: str, operation: str, payload: Mapping[str, object], **_kwargs: object
    ) -> dict[str, object]:
        assert peer.name == "studio"
        response = _receive(
            remote_config, remote_store, encode_request(machine, operation, payload)
        )
        assert response.returncode == 0
        decoded = decode_response(response.stdout, "studio")
        if operation == DELIVER_DM:
            attempts.append(payload)
            if len(attempts) == 1:
                if fault == "timeout":
                    raise ExchangeError("timeout", "lost response")
                return decoded | {"recipient": "studio/other"}
        return decoded

    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    sent = cb("--as", "alex", "dm", "studio/sam", "hi", "--no-ping", "--json")
    message_id = sent.json()["message"]["id"]
    first_sync = cb("federation", "sync", "--json")
    assert first_sync.code == 1
    assert first_sync.json()["peers"][0]["outbox"]["error"]["kind"] == fault
    waiting = cb("--as", "alex", "receipts", message_id, "--json").json()["receipts"][0]
    assert waiting["delivery"] == {"state": "queued", "error": None}
    assert cb("federation", "sync").code == 0
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    done = cb("--as", "alex", "receipts", message_id, "--json").json()["receipts"][0]
    assert (done["delivery"], done["read_at"]) == ({"state": "received", "error": None}, None)
    with closing(open_store(remote_store)) as conn:
        assert conn.execute("SELECT body FROM messages").fetchall()[0]["body"] == "hi"
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 1


def test_permanent_refusal_settles_dependent_replies_and_continues_independent_work(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paired_sender()
    attempted: list[object] = []

    def exchange(
        _peer: Peer, _machine: str, operation: str, payload: Mapping[str, object], **_kwargs: object
    ) -> dict[str, object]:
        if operation == DIRECTORY:
            return {"roster": [{"handle": "sam", "kind": "agent"}]}
        body = payload["body"]
        attempted.append(body)
        if body == "first":
            raise ExchangeError("rejected", "unknown local recipient", code="unknown_recipient")
        return {
            "operation": operation,
            "origin": payload["origin"],
            "recipient": payload["recipient"],
        }

    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    assert cb("--as", "alex", "dm", "studio/sam", "first").code == 0
    assert (
        cb("--as", "alex", "dm", "studio/sam", "child", "--reply-to", "cb_000000000001").code == 0
    )
    assert cb("--as", "alex", "dm", "studio/sam", "independent").code == 0
    result = cb("federation", "sync", "--json")
    assert result.code == 1
    assert result.json()["peers"][0]["outbox"] == {"completed": 1, "failed": 2, "queued": 0}
    assert attempted == ["first", "independent"]
    assert [
        cb("--as", "alex", "receipts", f"cb_{number:012x}", "--json").json()["receipts"][0][
            "delivery"
        ]
        for number in (1, 2, 3)
    ] == [
        {"state": "failed", "error": "unknown_recipient"},
        {"state": "failed", "error": "parent_delivery_failed"},
        {"state": "received", "error": None},
    ]


def test_a_temporarily_missing_parent_does_not_hold_later_independent_work(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paired_sender()
    attempted: list[object] = []

    def exchange(
        _peer: Peer, _machine: str, operation: str, payload: Mapping[str, object], **_kwargs: object
    ) -> dict[str, object]:
        if operation == DIRECTORY:
            return {"roster": [{"handle": "sam", "kind": "agent"}]}
        body = payload["body"]
        attempted.append(body)
        if body == "child":
            raise ExchangeError("temporary", "parent has not arrived", code="missing_parent")
        return {
            "operation": operation,
            "origin": payload["origin"],
            "recipient": payload["recipient"],
        }

    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    monkeypatch.setattr("callboard.cli.federation.MAX_WORK_PER_PEER", 1)
    assert cb("--as", "alex", "dm", "studio/sam", "first").code == 0
    assert cb("federation", "sync").code == 0
    assert (
        cb("--as", "alex", "dm", "studio/sam", "child", "--reply-to", "cb_000000000001").code == 0
    )
    assert cb("--as", "alex", "dm", "studio/sam", "independent").code == 0
    waiting = cb("federation", "sync", "--json")
    done = cb("federation", "sync", "--json")
    assert (waiting.code, done.code) == (0, 0)
    assert waiting.json()["peers"][0]["outbox"]["queued"] == 2
    assert done.json()["peers"][0]["outbox"] == {"completed": 1, "failed": 0, "queued": 1}
    assert attempted == ["first", "child", "independent"]


def test_read_ack_is_idempotent_and_bound_to_original_recipient(cb: Callboard) -> None:
    config = _paired_sender(peers=("studio", "shed"))
    store = store_path(os.environ).resolve()
    message_id = "cb_000000000001"
    assert cb("--as", "alex", "dm", "studio/sam", "hello", "--no-ping").code == 0
    wire_id = rows("SELECT wire_id FROM message_origins WHERE message_id = ?", message_id)[0][0]
    payload = {
        "origin": {"machine": "laptop", "id": wire_id},
        "reader": "studio/sam",
        "read_at": CLOCK,
    }

    def ack(peer: str, fields: Mapping[str, object]) -> dict[str, object]:
        frame = encode_request(peer, READ_ACK, fields)
        outcome = _receive(config, store, frame, peer=peer)
        assert (outcome.returncode, outcome.stderr) == (0, b"")
        return decode_response(outcome.stdout, "laptop")

    for peer, reader in [("shed", "shed/sam"), ("studio", "studio/other")]:
        with pytest.raises(ExchangeError) as failure:
            ack(peer, payload | {"reader": reader})
        assert (failure.value.kind, failure.value.code) == ("rejected", "unknown_receipt")
    queued = cb("--as", "alex", "receipts", message_id, "--json").json()["receipts"][0]
    assert queued["read_at"] is None and queued["delivery"]["state"] == "queued"
    first_ack = ack("studio", payload)
    assert (
        first_ack
        == ack("studio", payload)
        == {
            "operation": READ_ACK,
            "origin": payload["origin"],
            "recipient": "studio/sam",
        }
    )
    with pytest.raises(ExchangeError) as conflict:
        ack("studio", payload | {"read_at": "2026-12-01T01:00:00Z"})
    assert (conflict.value.kind, conflict.value.code) == ("rejected", "unknown_receipt")
    final = cb("--as", "alex", "receipts", message_id, "--json").json()["receipts"][0]
    assert (final["read_at"], final["delivery"]) == (CLOCK, {"state": "received", "error": None})
    assert rows("SELECT operation FROM federation_outbox") == []


def test_read_mark_and_ack_queue_rollback_together(cb: Callboard) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    _accepted(store, config, _direct())
    peek = cb("--as", "sam", "read", "@laptop/alex", "--peek", "--json")
    assert peek.code == 0
    message_id = peek.json()["messages"][0]["id"]
    assert rows("SELECT operation FROM federation_outbox") == []
    with closing(open_store(store)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_ack BEFORE INSERT ON federation_outbox "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        failed = cb("--as", "sam", "read", message_id, "--json")
        assert failed.json()["error"]["code"] == "store_unavailable"
        assert cb("--as", "sam", "inbox").out == "@laptop/alex  1 unread\n"
        conn.execute("DROP TRIGGER reject_ack")
    assert cb("--as", "sam", "read", message_id).code == 0
    assert cb("--as", "sam", "read", message_id).code == 0
    assert cb("--as", "sam", "inbox").out == "no unread messages\n"
    queued = rows("SELECT operation, peer, payload FROM federation_outbox")
    op, peer, payload = queued[0]
    assert (len(queued), op, peer) == (1, READ_ACK, "laptop")
    assert json.loads(payload) == {
        "origin": FIRST_ORIGIN,
        "reader": "studio/sam",
        "read_at": CLOCK,
    }


def _receiver_config(*, wake: bool = False, interrupt: bool = False) -> Path:
    path = _config("studio", "laptop")
    with path.open("a", encoding="utf-8") as config:
        config.write(
            f"\nallow_wake = {json.dumps(wake)}\nallow_interrupt = {json.dumps(interrupt)}\n"
        )
    return path


def _bellhop_send_calls(bellhop: FakeBellhop) -> list[dict[str, object]]:
    return [entry for entry in bellhop.entries() if entry["argv"][0] == "send"]


@pytest.mark.parametrize(
    ("wake", "interrupt", "expected_level"),
    [(False, False, "idle"), (True, False, "idle"), (False, True, "now"), (True, True, "now")],
)
def test_remote_notice_is_id_only_and_obeys_independent_policy(
    cb: Callboard, bellhop: FakeBellhop, wake: bool, interrupt: bool, expected_level: str
) -> None:
    config = _receiver_config(wake=wake, interrupt=interrupt)
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    bellhop.replay("send", "send-confirmed.json")
    _accepted(store, config, _direct(ping="now"))
    assert _bellhop_send_calls(bellhop) == []
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 1
    (call,) = _bellhop_send_calls(bellhop)
    message_id = cb("--as", "sam", "history", "@laptop/alex", "--json").json()["messages"][0]["id"]
    argv = call["argv"]
    assert isinstance(argv, list)
    assert argv[:4] == ["send", "alpha", "--urgency", expected_level]
    assert ("--wake" in argv) == wake
    assert argv[argv.index("--from") + 1] == "callboard-federation"
    assert call["stdin"] == (
        f"callboard {message_id} remote dm from laptop/alex; read: callboard read {message_id}"
    )
    receipt = cb("--as", "sam", "receipts", message_id, "--json").json()["receipts"][0]
    assert (receipt["ping_state"], receipt["inline"], receipt["read_at"]) == (
        "confirmed",
        False,
        None,
    )
    assert cb("--as", "sam", "inbox").out == "@laptop/alex  1 unread\n"


def test_remote_notice_retry_checks_current_policy_and_route(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _receiver_config(wake=True, interrupt=True)
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    bellhop.replay("send", "send-usage.json")
    _accepted(store, config, _direct(ping="now"))
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 0
    _receiver_config()
    seed(("sam", "beta"), replace_route="alpha")
    bellhop.replay("send", "send-confirmed.json")
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 1
    first, second = _bellhop_send_calls(bellhop)
    left, right = first["argv"], second["argv"]
    assert isinstance(left, list) and isinstance(right, list)
    assert left[:5] == ["send", "alpha", "--urgency", "now", "--wake"]
    assert right[:5] == ["send", "beta", "--urgency", "idle", "--or-hold"]
    assert left[left.index("--key") + 1] == right[right.index("--key") + 1]
    assert first["stdin"] == second["stdin"]


def test_delayed_remote_notice_refreshes_without_reading_the_message(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _receiver_config()
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    bellhop.replay("send", "send-sent.json")
    bellhop.replay("status", "status-confirmed.json")
    _accepted(store, config, _direct(ping="idle") | {"created_at": "2026-11-14T07:00:00Z"})
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 1
    assert rows("SELECT ping_state, read_at FROM receipts") == [("sent", None)]

    assert cb("--as", "sam", "inbox").out == "@laptop/alex  1 unread\n"
    assert rows("SELECT ping_state, read_at FROM receipts") == [("confirmed", None)]
    assert rows("SELECT operation FROM federation_outbox") == []

    assert cb("--as", "sam", "read", "@laptop/alex").code == 0
    assert rows("SELECT ping_state, read_at FROM receipts") == [("confirmed", CLOCK)]
    assert rows("SELECT operation FROM federation_outbox") == [(READ_ACK,)]


def test_remote_notice_timeouts_make_room_for_another_route(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    _receiver_config()
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"), ("jo", "beta"))
    with closing(open_store(store)) as conn:
        pin_machine(conn, "studio")
        for seq in range(1, 66):
            payload = _direct(
                origin={"machine": "laptop", "id": f"{seq:032x}"},
                recipient="studio/sam" if seq < 65 else "studio/jo",
                ping="idle",
            )
            receive_direct(conn, decode_direct(payload, "laptop", "studio"), f"cb_{seq:012x}")

    routes: list[str] = []

    def send(_caller: Caller, arguments: Sequence[str], **_kwargs: object) -> Reply:
        assert arguments[0] == "send"
        route = arguments[1]
        routes.append(route)
        if route == "alpha":
            raise BellhopTimeout("simulated Bellhop timeout", code="bellhop_failed")
        return Reply(0, {"status": "ok", "message": {"id": "bh_notice", "state": "sent"}})

    def exchange(
        _peer: Peer,
        _machine: str,
        operation: str,
        _payload: Mapping[str, object],
        **_kwargs: object,
    ) -> dict[str, object]:
        assert operation == DIRECTORY
        return {"roster": []}

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr("callboard.cli.federation.exchange", exchange)
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 0
    assert routes == ["alpha"] * 64

    routes.clear()
    sync = cb("federation", "sync", "--json")
    assert sync.json().get("notifications") == 1
    assert (len(routes), routes.count("beta")) == (64, 1)
    assert rows(
        "SELECT recipient, ping_state, count(*) FROM receipts"
        " GROUP BY recipient, ping_state ORDER BY recipient"
    ) == [("jo", "sent", 1), ("sam", "pending", 64)]


def test_remote_notice_skipped_at_deadline_gets_the_next_attempt(
    bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _receiver_config()
    federation = load_config(config).federation
    assert federation is not None
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"), ("jo", "beta"))
    _accepted(store, config, _direct(ping="idle"))
    _accepted(store, config, _direct(origin=SECOND_ORIGIN, recipient="studio/jo", ping="idle"))

    now = 0.0
    routes: list[str] = []

    def exchange(argv: Sequence[str], *unused: object) -> tuple[int, bytes, bytes]:
        nonlocal now
        route = argv[2]
        routes.append(route)
        if route == "alpha":
            now = 1.0
            raise subprocess.TimeoutExpired(argv, 1.0)
        payload = {"schema_version": 1, "status": "ok", "message": {"id": "bh_jo", "state": "sent"}}
        return 0, json.dumps(payload).encode(), b""

    caller = Caller(("/fake/bellhop",), {}, deadline=1.0, budget=1.0)
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    monkeypatch.setattr("callboard.ping.ring_one", partial(ring_one, now=lambda: now))
    monkeypatch.setattr("callboard.bellhop_client._exchange", exchange)
    with closing(open_store(store, check_same_thread=False)) as conn:
        assert ring_remote_messages(conn, federation, caller, CLOCK)[0] == 0
        assert routes == ["alpha"]
        assert rows(
            "SELECT recipient, ping_state, remote_ring_deferrals FROM receipts ORDER BY recipient"
        ) == [("jo", "pending", 0), ("sam", "pending", 1)]

        now = 0.0
        assert ring_remote_messages(conn, federation, caller, CLOCK)[0] == 1
        assert routes == ["alpha", "beta", "alpha"]
        assert rows("SELECT bellhop_id, ping_state FROM receipts WHERE recipient = 'jo'") == [
            ("bh_jo", "sent")
        ]


def test_remote_notice_not_started_does_not_increment_deferrals(
    bellhop: FakeBellhop, tmp_path: Path
) -> None:
    config = _receiver_config()
    federation = load_config(config).federation
    assert federation is not None
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"), ("jo", "beta"))
    _accepted(store, config, _direct(ping="idle"))
    _accepted(store, config, _direct(origin=SECOND_ORIGIN, recipient="studio/jo", ping="idle"))

    missing = caller_for((str(tmp_path / "no-such-bellhop"),), {}, 5.0)
    with closing(open_store(store, check_same_thread=False)) as conn:
        count, warnings = ring_remote_messages(conn, federation, missing, CLOCK)
    assert count == 0
    assert len(warnings) == 2
    assert all("ring not sent for " in warning for warning in warnings)
    assert rows(
        "SELECT recipient, ping_state, remote_ring_deferrals FROM receipts ORDER BY recipient"
    ) == [("jo", "pending", 0), ("sam", "pending", 0)]


@pytest.mark.parametrize("accept_first", [False, True])
def test_overlapping_remote_notice_refusal_preserves_the_accepted_message(
    cb: Callboard, bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch, accept_first: bool
) -> None:
    config = _receiver_config()
    federation = load_config(config).federation
    assert federation is not None
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    _accepted(store, config, _direct(ping="idle"))

    accepted_at = "2026-11-14T08:59:00Z"
    accepted = Reply(0, {"status": "ok", "message": {"id": "bh_000000000001", "state": "sent"}})
    refused = Reply(3, {"status": "error", "error": {"code": "target_not_found"}})
    first, last = (accepted, refused) if accept_first else (refused, accepted)
    keys: list[str] = []

    def send(caller: Caller, arguments: Sequence[str], **_kwargs: object) -> Reply:
        keys.append(arguments[arguments.index("--key") + 1])
        if caller.env["DISPATCH"] == "nested":
            return first
        nested = caller_for(caller.command, {"DISPATCH": "nested"}, 10)
        with closing(open_store(store, check_same_thread=False)) as other:
            assert (
                ring_remote_messages(
                    other, federation, nested, accepted_at if accept_first else CLOCK
                )[0]
                == 1
            )
        return last

    caller = caller_for(("/fake/bellhop",), {"DISPATCH": "outer"}, 10)
    with (
        monkeypatch.context() as patch,
        closing(open_store(store, check_same_thread=False)) as conn,
    ):
        patch.setattr("callboard.ping.call", send)
        assert (
            ring_remote_messages(conn, federation, caller, CLOCK if accept_first else accepted_at)[
                0
            ]
            == 1
        )

    [(message_id,)] = rows("SELECT id FROM messages")
    assert keys == [f"{message_id}:sam"] * 2
    assert rows("SELECT bellhop_id, ping_state, bellhop_submitted_at, read_at FROM receipts") == [
        ("bh_000000000001", "sent", accepted_at, None)
    ]

    bellhop.replay("status", "status-confirmed.json")
    assert cb("--as", "sam", "inbox").out == "@laptop/alex  1 unread\n"
    assert rows("SELECT ping_state, read_at FROM receipts") == [("confirmed", None)]


def test_revoking_a_peer_blocks_reception_and_pending_notices(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _receiver_config(wake=True, interrupt=True)
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    bellhop.replay("send", "send-confirmed.json")
    _accepted(store, config, _direct(ping="now"))
    _config("studio")
    payload = _direct(origin=SECOND_ORIGIN, ping="now")
    denied = _receive(config, store, encode_request("laptop", DELIVER_DM, payload))
    assert (denied.returncode, denied.stdout, denied.stderr) == (
        1,
        b"",
        b"callboard: federation request refused\n",
    )
    assert cb("doctor", "--reping", "--json").json()["repinged"] == 0
    assert _bellhop_send_calls(bellhop) == []
    assert cb("--as", "sam", "inbox").out == "@laptop/alex  1 unread\n"


def test_notice_requests_for_a_human_create_an_unrung_receipt(cb: Callboard) -> None:
    config = _receiver_config(wake=True, interrupt=True)
    store = store_path(os.environ).resolve()
    seed(("sam", None))
    _accepted(store, config, _direct(ping="now"))
    history = cb("--as", "sam", "history", "@laptop/alex", "--json").json()["messages"]
    receipt = cb("--as", "sam", "receipts", history[0]["id"], "--json").json()["receipts"][0]
    assert (receipt["recipient"], receipt["ping"], receipt["ping_state"]) == ("sam", "none", None)
    assert cb("--as", "sam", "inbox").out == "@laptop/alex  1 unread\n"


def test_contacts_report_only_recorded_remote_read_ack(cb: Callboard, bellhop: FakeBellhop) -> None:
    config = _paired_sender()
    store = store_path(os.environ).resolve()
    sent = cb("--as", "alex", "dm", "studio/sam", "hello", "--no-ping", "--json")
    assert sent.code == 0
    message_id = sent.json()["message"]["id"]
    before = cb("--as", "alex", "contacts", "--json")
    assert before.code == 0, before.err
    row = before.json()["contacts"][0]
    assert (row["handle"], row["presence"], row["away"], row["ring"]) == (
        "studio/sam",
        "unknown",
        None,
        "unknown",
    )
    assert row["unread_by_them"] == 1
    wire_id = rows("SELECT wire_id FROM message_origins WHERE message_id = ?", message_id)[0][0]
    payload = {
        "origin": {"machine": "laptop", "id": wire_id},
        "reader": "studio/sam",
        "read_at": CLOCK,
    }
    received = _receive(config, store, encode_request("studio", READ_ACK, payload), peer="studio")
    assert received.returncode == 0
    after = cb("--as", "alex", "contacts", "--json")
    assert after.code == 0
    assert after.json()["contacts"][0]["unread_by_them"] == 0
    assert bellhop.calls() == []


def test_a_remote_message_read_while_its_ring_was_being_sent_is_settled(
    bellhop: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _receiver_config()
    federation = load_config(config).federation
    assert federation is not None
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    _accepted(store, config, _direct(ping="idle"))
    bellhop.replay("send", "send-pending.json")
    ring_id = "bh_000000000001"
    settled = {"id": ring_id, "state": "read", "detail": "settled before delivery"}
    bellhop.respond(
        "settle", {"schema_version": 1, "status": "ok", "warnings": [], "messages": [settled]}
    )

    def reading_first(ring: Ring, *args: Any, **kwargs: Any) -> Rung:
        rung = ring_one(ring, *args, **kwargs)
        with closing(open_store(store)) as other, write(other):
            mark_read(other, [ring.message_id], ring.recipient, CLOCK)
        return rung

    monkeypatch.setattr("callboard.ping.ring_one", reading_first)
    with closing(open_store(store, check_same_thread=False)) as conn:
        caller = caller_for(("bellhop",), os.environ, 20.0)
        assert ring_remote_messages(conn, federation, caller, CLOCK) == (1, [])
    assert [call for call in bellhop.calls() if call[0] == "settle"] == [
        ["settle", ring_id, "--json"]
    ]
    assert rows("SELECT ping_state FROM receipts") == [("read",)]


def test_group_edit_and_metadata_wire_round_trip_and_strict_validation() -> None:
    key = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    origin = Origin("studio", "22222222222222222222222222222222")

    rename = GroupEdit(key, origin, "studio/sam", "rename", "platform", None, 2)
    assert decode_group(rename.request(), "studio", "laptop") == rename

    describe = GroupEdit(key, origin, "studio/sam", "describe", None, "  release team  ", 2)
    assert decode_group(describe.request(), "studio", "laptop") == GroupEdit(
        key, origin, "studio/sam", "describe", None, "release team", 2
    )

    clear = GroupEdit(key, origin, "studio/sam", "describe", None, "   ", 2)
    assert decode_group(clear.request(), "studio", "laptop") == GroupEdit(
        key, origin, "studio/sam", "describe", None, None, 2
    )

    metadata = GroupMetadata(key, 3, "platform", "  shared ops  ")
    assert decode_group(metadata.request(), "laptop", "studio") == GroupMetadata(
        key, 3, "platform", "shared ops"
    )
    cleared_metadata = GroupMetadata(key, 4, "platform", None)
    assert decode_group(cleared_metadata.request(), "laptop", "studio") == cleared_metadata

    bad_edits: list[tuple[dict[str, object], str, str]] = [
        ({**rename.request().payload, "extra": 1}, "studio", "laptop"),
        (
            {k: v for k, v in rename.request().payload.items() if k != "admission"},
            "studio",
            "laptop",
        ),
        (rename.request().payload, "studio", "shed"),
        (
            {**rename.request().payload, "origin": {"machine": "shed", "id": origin.id}},
            "studio",
            "laptop",
        ),
        ({**rename.request().payload, "actor": "shed/sam"}, "studio", "laptop"),
        ({**rename.request().payload, "name": "laptop/platform"}, "studio", "laptop"),
        ({**rename.request().payload, "description": "no desc on rename"}, "studio", "laptop"),
        ({**describe.request().payload, "name": "platform"}, "studio", "laptop"),
        (
            {**describe.request().payload, "description": "x" * (DESCRIPTION_LIMIT + 1)},
            "studio",
            "laptop",
        ),
        ({**describe.request().payload, "description": "bad\ud800utf8"}, "studio", "laptop"),
        ({**describe.request().payload, "description": 42}, "studio", "laptop"),
        ({**rename.request().payload, "action": "delete"}, "studio", "laptop"),
        ({**rename.request().payload, "admission": 0}, "studio", "laptop"),
    ]
    for payload, peer, machine in bad_edits:
        with pytest.raises(ExchangeError) as failure:
            decode_group(Request(GROUP_EDIT, payload), peer, machine)
        assert (failure.value.kind, failure.value.code) == ("rejected", "invalid_request")

    bad_metadata: list[tuple[dict[str, object], str, str]] = [
        ({**metadata.request().payload, "extra": 1}, "laptop", "studio"),
        (
            {k: v for k, v in metadata.request().payload.items() if k != "description"},
            "laptop",
            "studio",
        ),
        (metadata.request().payload, "shed", "studio"),
        ({**metadata.request().payload, "name": "laptop/platform"}, "laptop", "studio"),
        (
            {**metadata.request().payload, "description": "x" * (DESCRIPTION_LIMIT + 1)},
            "laptop",
            "studio",
        ),
        ({**metadata.request().payload, "description": "bad\ud800utf8"}, "laptop", "studio"),
        ({**metadata.request().payload, "description": 123}, "laptop", "studio"),
        ({**metadata.request().payload, "revision": 0}, "laptop", "studio"),
    ]
    for payload, peer, machine in bad_metadata:
        with pytest.raises(ExchangeError) as failure:
            decode_group(Request(GROUP_METADATA, payload), peer, machine)
        assert (failure.value.kind, failure.value.code) == ("rejected", "invalid_request")


def test_group_edit_enforces_action_invariants() -> None:
    key = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    origin = Origin("studio", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    with pytest.raises(ValueError, match="rename edit requires name"):
        GroupEdit(key, origin, "studio/sam", "rename", None, None, 1)
    with pytest.raises(ValueError, match="rename edit requires name"):
        GroupEdit(key, origin, "studio/sam", "rename", "crew", "extra", 1)
    with pytest.raises(ValueError, match="describe edit cannot carry a name"):
        GroupEdit(key, origin, "studio/sam", "describe", "crew", "text", 1)


def test_enqueue_metadata_replaces_only_older_metadata_for_same_peer_and_group(
    cb: Callboard,
) -> None:
    store = store_path(os.environ).resolve()
    group_a = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    group_b = GroupKey("laptop", "dev", "22222222222222222222222222222222", 1)
    with closing(open_store(store)) as conn, write(conn):
        enqueue_metadata(conn, "laptop", "studio", GroupMetadata(group_a, 1, "ops", "first"))
        enqueue_metadata(conn, "laptop", "studio", GroupMetadata(group_b, 1, "dev", "other"))
        enqueue_metadata(conn, "laptop", "shed", GroupMetadata(group_a, 1, "ops", "peer copy"))
        enqueue_metadata(
            conn,
            "laptop",
            "studio",
            GroupMetadata(group_a, 2, "platform", "second"),
            lane="relay",
        )
        enqueue_metadata(
            conn,
            "laptop",
            "shed",
            GroupMetadata(group_a, 3, "platform", "progress copy"),
            lane="progress",
        )

    queued = [
        (peer, json.loads(payload), relay)
        for peer, payload, relay in rows(
            "SELECT peer, payload, relay FROM federation_outbox WHERE operation = ? ORDER BY seq",
            GROUP_METADATA,
        )
    ]
    assert queued == [
        ("studio", GroupMetadata(group_b, 1, "dev", "other").request().payload, 0),
        ("studio", GroupMetadata(group_a, 2, "platform", "second").request().payload, 1),
        ("shed", GroupMetadata(group_a, 3, "platform", "progress copy").request().payload, 0),
    ]
    assert rows("SELECT pending_count, relay_count FROM federation_capacity") == [(3, 1)]


def test_next_work_orders_active_membership_ahead_of_group_metadata(cb: Callboard) -> None:
    store = store_path(os.environ).resolve()
    group_a = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    group_b = GroupKey("laptop", "dev", "22222222222222222222222222222222", 1)
    grant_a = GroupMembership(group_a, "studio/sam", 1, True, False, "laptop/alex", CLOCK).request()
    revoke_b = GroupMembership(
        group_b, "studio/sam", 2, False, False, "laptop/alex", CLOCK
    ).request()
    meta_a = GroupMetadata(group_a, 1, "platform", "ops desc")
    meta_b = GroupMetadata(group_b, 1, "eng", "dev desc")

    with closing(open_store(store)) as conn:
        with write(conn):
            enqueue_metadata(conn, "laptop", "studio", meta_a)
            enqueue(conn, "laptop", "studio", grant_a)
            enqueue_metadata(conn, "laptop", "studio", meta_b)
            enqueue(conn, "laptop", "studio", revoke_b)

        first = next_work(conn, "studio", [])
        assert first is not None
        assert first.request == grant_a

        second = next_work(conn, "studio", [first.seq])
        assert second is not None
        assert second.request == meta_b.request()

        with write(conn):
            defer_work(conn, first)
        unblocked = next_work(conn, "studio", [])
        assert unblocked is not None
        assert unblocked.request == meta_a.request()

        assert settle_work(conn, first) is True
        after_grant = next_work(conn, "studio", [])
        assert after_grant is not None
        assert after_grant.request == meta_a.request()


def test_next_work_preserves_fifo_order_for_group_edits_per_group(cb: Callboard) -> None:
    store = store_path(os.environ).resolve()
    group_a = GroupKey("studio", "ops", "11111111111111111111111111111111", 1)
    group_b = GroupKey("studio", "dev", "22222222222222222222222222222222", 1)
    edit_a1 = GroupEdit.rename(
        group_a, Origin("laptop", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"), "laptop/alex", "first", 1
    ).request()
    edit_a2 = GroupEdit.rename(
        group_a, Origin("laptop", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"), "laptop/alex", "second", 1
    ).request()
    edit_b1 = GroupEdit.rename(
        group_b, Origin("laptop", "cccccccccccccccccccccccccccccccc"), "laptop/alex", "other", 1
    ).request()

    with closing(open_store(store)) as conn:
        with write(conn):
            enqueue(conn, "laptop", "studio", edit_a1)
            first = next_work(conn, "studio", [])
            assert first is not None
            defer_work(conn, first)
            enqueue(conn, "laptop", "studio", edit_a2)
            enqueue(conn, "laptop", "studio", edit_b1)

        picked_b = next_work(conn, "studio", [])
        assert picked_b is not None
        assert picked_b.request == edit_b1
        assert settle_work(conn, picked_b) is True

        picked_a1 = next_work(conn, "studio", [])
        assert picked_a1 is not None
        assert picked_a1.request == edit_a1
        assert next_work(conn, "studio", [picked_a1.seq]) is None

        assert settle_work(conn, picked_a1) is True
        picked_a2 = next_work(conn, "studio", [])
        assert picked_a2 is not None
        assert picked_a2.request == edit_a2


def test_drain_peer_defers_unsupported_group_metadata_and_edit_without_blocking(
    cb: Callboard,
) -> None:
    config = _config("laptop", "studio")
    federation = load_config(config).federation
    assert federation is not None
    peer = federation.peers[0]
    store = store_path(os.environ).resolve()
    key = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    key_two = GroupKey("laptop", "dev", "55555555555555555555555555555555", 1)
    peer_key = GroupKey("studio", "team", "22222222222222222222222222222222", 1)
    peer_key_two = GroupKey("studio", "eng", "66666666666666666666666666666666", 1)
    meta_one = GroupMetadata(key, 1, "platform", "shared")
    meta_two = GroupMetadata(key_two, 1, "infra", "second")
    edit_req = GroupEdit.rename(
        peer_key, Origin("laptop", "33333333333333333333333333333333"), "laptop/alex", "core", 1
    ).request()
    edit_two = GroupEdit.describe(
        peer_key_two, Origin("laptop", "77777777777777777777777777777777"), "laptop/alex", "hi", 1
    ).request()
    change_req = GroupChange(
        peer_key,
        Origin("laptop", "44444444444444444444444444444444"),
        "laptop/alex",
        "human",
        "remove",
        "laptop/alex",
        1,
    ).request()
    membership_req = GroupMembership(
        key, "studio/sam", 2, False, False, "laptop/alex", CLOCK
    ).request()

    upgraded = False
    delivered: list[str] = []

    def send(
        _peer: Peer, _machine: str, operation: str, payload: Mapping[str, object]
    ) -> dict[str, object]:
        delivered.append(operation)
        if not upgraded and operation in (GROUP_METADATA, GROUP_EDIT, GROUP_CHANGE):
            raise ExchangeError("rejected", "unsupported operation", code="unsupported_operation")
        return group_accepted(Request(operation, dict(payload)))

    with closing(open_store(store)) as conn:
        with write(conn):
            enqueue_metadata(conn, "laptop", "studio", meta_one)
            enqueue_metadata(conn, "laptop", "studio", meta_two)
            enqueue(conn, "laptop", "studio", edit_req)
            enqueue(conn, "laptop", "studio", edit_two)
            enqueue(conn, "laptop", "studio", membership_req)
            enqueue(conn, "laptop", "studio", change_req)

        first = drain_peer(conn, "laptop", peer, send)
        assert (
            first.completed,
            first.failed,
            first.remaining,
            first.error,
            first.cooldown_operations,
        ) == (1, 1, 4, None, (GROUP_METADATA, GROUP_EDIT))
        assert delivered == [GROUP_METADATA, GROUP_EDIT, GROUP_MEMBERSHIP, GROUP_CHANGE]
        assert rows("SELECT operation, deferrals FROM federation_outbox ORDER BY seq") == [
            (GROUP_METADATA, 1),
            (GROUP_METADATA, 0),
            (GROUP_EDIT, 1),
            (GROUP_EDIT, 0),
        ]

        upgraded = True
        delivered.clear()
        second = drain_peer(conn, "laptop", peer, send)
        assert (
            second.completed,
            second.failed,
            second.remaining,
            second.error,
            second.cooldown_operations,
        ) == (4, 0, 0, None, ())
        assert sorted(delivered) == [GROUP_EDIT, GROUP_EDIT, GROUP_METADATA, GROUP_METADATA]
        assert rows("SELECT operation FROM federation_outbox") == []


def test_worker_peer_cools_down_cooldown_operations_without_backing_off_posts(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _config("laptop", "studio")
    federation = load_config(config).federation
    assert federation is not None
    peer = federation.peers[0]
    store = store_path(os.environ).resolve()
    key = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    meta = GroupMetadata(key, 1, "platform", "shared")
    membership = GroupMembership(key, "studio/sam", 2, False, False, "laptop/alex", CLOCK).request()
    retryable = GroupMembership(key, "studio/sam", 3, True, False, "laptop/alex", CLOCK).request()

    now = [100.0]
    upgraded = False
    defer_membership = False
    probed: list[str] = []

    def fake_exchange(
        _peer: Peer,
        _sender: str,
        operation: str,
        payload: Mapping[str, object],
        **_kwargs: object,
    ) -> dict[str, object]:
        probed.append(operation)
        if not upgraded and operation == GROUP_METADATA:
            raise ExchangeError("rejected", "unsupported operation", code="unsupported_operation")
        if defer_membership and operation == GROUP_MEMBERSHIP:
            raise ExchangeError("temporary", "intake busy", code="intake_capacity")
        return group_accepted(Request(operation, dict(payload)))

    monkeypatch.setattr("callboard.cli.federation.time.monotonic", lambda: now[0])
    monkeypatch.setattr("callboard.cli.federation._check_credentials", lambda _peer: None)
    monkeypatch.setattr("callboard.cli.federation.exchange", fake_exchange)
    paths = cli.WorkerPaths(config, store, tmp_path / "bellhop")
    schedule = cli.PeerSchedule(peer, due=100.0, roster_due=200.0)
    reports: list[str] = []

    with closing(open_store(store)) as conn:
        with write(conn):
            pin_machine(conn, "laptop")
            enqueue_metadata(conn, "laptop", "studio", meta)

        schedule = cli._worker_peer(conn, "laptop", schedule, paths, lambda: CLOCK, reports.append)
        assert (probed, schedule.backoff, schedule.due, schedule.cooldown_until, reports) == (
            [GROUP_METADATA],
            0.0,
            100.0 + cli.POLL_SECONDS,
            ((GROUP_METADATA, 100.0 + cli.MAX_BACKOFF_SECONDS),),
            [],
        )

        probed.clear()
        now[0] = 102.0
        with write(conn):
            enqueue(conn, "laptop", "studio", membership)
        schedule = cli._worker_peer(conn, "laptop", schedule, paths, lambda: CLOCK, reports.append)
        assert (probed, schedule.backoff, schedule.due) == (
            [GROUP_MEMBERSHIP],
            0.0,
            102.0 + cli.POLL_SECONDS,
        )

        probed.clear()
        defer_membership = True
        now[0] = 100.0 + cli.MAX_BACKOFF_SECONDS - cli.POLL_SECONDS
        with write(conn):
            enqueue(conn, "laptop", "studio", retryable)
        schedule = cli._worker_peer(conn, "laptop", schedule, paths, lambda: CLOCK, reports.append)
        assert (probed, schedule.backoff, schedule.due, schedule.next_due) == (
            [GROUP_MEMBERSHIP],
            cli.POLL_SECONDS * 2,
            now[0] + cli.POLL_SECONDS * 2,
            now[0] + cli.POLL_SECONDS * 2,
        )
        assert schedule.due > 100.0 + cli.MAX_BACKOFF_SECONDS

        probed.clear()
        defer_membership = False
        upgraded = True
        now[0] = schedule.next_due
        schedule = cli._worker_peer(conn, "laptop", schedule, paths, lambda: CLOCK, reports.append)
        assert (sorted(probed), schedule.backoff, schedule.cooldown_until) == (
            [GROUP_MEMBERSHIP, GROUP_METADATA],
            0.0,
            (),
        )
        assert rows("SELECT operation FROM federation_outbox") == []


def test_worker_peer_cools_down_screening_unavailable_for_metadata_but_not_posts(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _config("laptop", "studio")
    federation = load_config(config).federation
    assert federation is not None
    peer = federation.peers[0]
    store = store_path(os.environ).resolve()
    key = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    meta = GroupMetadata(key, 1, "platform", "secret note")
    membership = GroupMembership(key, "studio/sam", 2, False, False, "laptop/alex", CLOCK).request()
    direct = Request("deliver_direct", _direct())

    now = [100.0]
    screening_down = True
    probed: list[str] = []

    def fake_exchange(
        _peer: Peer,
        _sender: str,
        operation: str,
        payload: Mapping[str, object],
        **_kwargs: object,
    ) -> dict[str, object]:
        probed.append(operation)
        if screening_down and operation in (GROUP_METADATA, "deliver_direct"):
            raise ExchangeError(
                "temporary", "screening is unavailable", code="screening_unavailable"
            )
        if operation == "deliver_direct":
            return accepted(Request(operation, dict(payload)))
        return group_accepted(Request(operation, dict(payload)))

    monkeypatch.setattr("callboard.cli.federation.time.monotonic", lambda: now[0])
    monkeypatch.setattr("callboard.cli.federation._check_credentials", lambda _peer: None)
    monkeypatch.setattr("callboard.cli.federation.exchange", fake_exchange)
    paths = cli.WorkerPaths(config, store, tmp_path / "bellhop")
    schedule = cli.PeerSchedule(peer, due=100.0, roster_due=200.0)
    reports: list[str] = []

    with closing(open_store(store)) as conn:
        with write(conn):
            pin_machine(conn, "laptop")
            enqueue_metadata(conn, "laptop", "studio", meta)
            enqueue(conn, "laptop", "studio", membership)

        schedule = cli._worker_peer(conn, "laptop", schedule, paths, lambda: CLOCK, reports.append)
        assert probed == [GROUP_METADATA, GROUP_MEMBERSHIP]
        assert schedule.backoff == 0.0
        assert schedule.due == 100.0 + cli.POLL_SECONDS
        assert any("screening is unavailable" in line for line in reports)
        assert not any("secret note" in line for line in reports)

        probed.clear()
        now[0] = 102.0
        with write(conn):
            enqueue(conn, "laptop", "studio", direct)
        schedule = cli._worker_peer(conn, "laptop", schedule, paths, lambda: CLOCK, reports.append)
        assert probed == ["deliver_direct"]
        assert schedule.backoff == cli.POLL_SECONDS * 2
        assert schedule.due == 102.0 + cli.POLL_SECONDS * 2

        probed.clear()
        screening_down = False
        now[0] = 100.0 + cli.MAX_BACKOFF_SECONDS
        schedule = cli._worker_peer(conn, "laptop", schedule, paths, lambda: CLOCK, reports.append)
        assert sorted(probed) == ["deliver_direct", GROUP_METADATA]
        assert schedule.backoff == 0.0
        assert rows("SELECT operation FROM federation_outbox") == []

        conflict_reports: list[str] = []

        def conflict(
            _peer: Peer,
            _sender: str,
            operation: str,
            _payload: Mapping[str, object],
            **_kwargs: object,
        ) -> dict[str, object]:
            assert operation == GROUP_METADATA
            raise ExchangeError("rejected", "group conflict", code="group_conflict")

        monkeypatch.setattr("callboard.cli.federation.exchange", conflict)
        with write(conn):
            enqueue_metadata(conn, "laptop", "studio", GroupMetadata(key, 2, "ops", "secret body"))
        now[0] += cli.POLL_SECONDS
        schedule = cli._worker_peer(
            conn, "laptop", schedule, paths, lambda: CLOCK, conflict_reports.append
        )
        assert (
            "studio outbox: metadata group:laptop/ops (name ops): group_conflict"
            in conflict_reports
        )
        assert not any("secret body" in line for line in conflict_reports)


def test_drain_peer_and_cli_report_edit_rejections_without_description_text(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config("studio", "laptop")
    federation = load_config(config).federation
    assert federation is not None
    peer = federation.peers[0]
    store = store_path(os.environ).resolve()
    seed(("sam", "alpha"))
    key = GroupKey("laptop", "ops", "11111111111111111111111111111111", 1)
    fallback_key = GroupKey("laptop", "old", "22222222222222222222222222222222", 1)
    private_text = "sensitive-description-must-not-leak"

    rename_origin = Origin("studio", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    describe_origin = Origin("studio", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    fallback_origin = Origin("studio", "cccccccccccccccccccccccccccccccc")
    change_origin = Origin("studio", "dddddddddddddddddddddddddddddddd")

    with closing(open_store(store)) as conn, write(conn):
        pin_machine(conn, "studio")
        define_group(conn, NewGroup("laptop/current", None, False), "sam", CLOCK, reuse=False)
        add_instance(conn, GroupInstance(key, "group:laptop/current", False, False))

    def reject(
        _peer: Peer, _machine: str, operation: str, payload: Mapping[str, object], **_kwargs: object
    ) -> dict[str, object]:
        if operation == DIRECTORY:
            return {"roster": []}
        if operation == GROUP_CHANGE:
            raise ExchangeError("rejected", "unknown target", code="unknown_handle")
        assert operation == GROUP_EDIT
        code = "group_exists" if payload["action"] == "rename" else "screening_rejected"
        raise ExchangeError("rejected", "group edit refused", code=code)

    with closing(open_store(store)) as conn, write(conn):
        enqueue(
            conn,
            "studio",
            "laptop",
            GroupEdit.rename(key, rename_origin, "studio/sam", "taken", 1).request(),
        )
        enqueue(
            conn,
            "studio",
            "laptop",
            GroupEdit.describe(key, describe_origin, "studio/sam", private_text, 1).request(),
        )
        enqueue(
            conn,
            "studio",
            "laptop",
            GroupEdit.rename(fallback_key, fallback_origin, "studio/sam", "other", 1).request(),
        )
        enqueue(
            conn,
            "studio",
            "laptop",
            GroupChange(
                key, change_origin, "studio/sam", "agent", "add", "shed/missing", 1
            ).request(),
        )

    monkeypatch.setattr("callboard.cli.federation.exchange", reject)
    synced_json = cb("federation", "sync", "laptop", "--json")
    assert synced_json.code == 1
    outbox = synced_json.json()["peers"][0]["outbox"]
    assert outbox["edit_rejections"] == [
        {
            "id": rename_origin.id,
            "action": "rename",
            "group": "group:laptop/current",
            "error": "group_exists",
            "name": "laptop/taken",
        },
        {
            "id": describe_origin.id,
            "action": "describe",
            "group": "group:laptop/current",
            "error": "screening_rejected",
            "name": None,
        },
        {
            "id": fallback_origin.id,
            "action": "rename",
            "group": "group:laptop/old",
            "error": "group_exists",
            "name": "laptop/other",
        },
    ]
    assert outbox["membership_rejections"] == [
        {
            "id": change_origin.id,
            "action": "add",
            "group": "group:laptop/current",
            "target": "shed/missing",
            "error": "unknown_handle",
        }
    ]
    assert private_text not in synced_json.out
    assert private_text not in synced_json.err

    with closing(open_store(store)) as conn, write(conn):
        enqueue(
            conn,
            "studio",
            "laptop",
            GroupEdit.describe(key, describe_origin, "studio/sam", private_text, 1).request(),
        )
        enqueue(
            conn,
            "studio",
            "laptop",
            GroupEdit.rename(fallback_key, fallback_origin, "studio/sam", "other", 1).request(),
        )
    synced = cb("federation", "sync", "laptop")
    assert synced.code == 1
    assert (
        f"laptop outbox: describe group:laptop/current ({describe_origin.id}): screening_rejected"
        in synced.err
    )
    assert (
        f"laptop outbox: rename group:laptop/old to group:laptop/other ({fallback_origin.id}):"
        " group_exists" in synced.err
    )
    assert private_text not in synced.err
    assert private_text not in synced.out

    with closing(open_store(store)) as conn:
        with write(conn):
            enqueue(
                conn,
                "studio",
                "laptop",
                GroupEdit.rename(key, rename_origin, "studio/sam", "taken", 1).request(),
            )
        drained = drain_peer(conn, "studio", peer, reject)
    assert drained.edit_rejections == (
        EditRejection(
            rename_origin.id,
            "rename",
            "group:laptop/current",
            "group_exists",
            "laptop/taken",
        ),
    )


OPENCODE_DM_ROUTE = "ses_f1e2d3c4b5a697887766554433221100"


def _join_exact_opencode_dm(cb: Callboard, bellhop: FakeBellhop, handle: str, route: str) -> None:
    bellhop.respond(
        "whoami",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "session": {
                "session_id": route,
                "harness": "opencode",
                "title": None,
                "agent": None,
            },
        },
    )
    assert cb("join", handle, "--native-session", route).code == 0


def _reply_direct(
    config_path_: Path,
    store: Path,
    payload: dict[str, object],
    *,
    receiver_clock: str,
    suffix: str,
) -> None:
    config = load_config(config_path_)
    runtime = Runtime(os.environ, lambda: receiver_clock, lambda: suffix, lambda: "")
    frame = encode_request("laptop", DELIVER_DM, payload)
    assert decode_response(cli._reply(frame, "laptop", config, store, runtime), "studio") == (
        accepted(Request(DELIVER_DM, payload))
    )


def test_paired_dm_timed_away_normal_controls_and_metadata(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", "sam-route"), ("rita", "rita-route"))
    _join_exact_opencode_dm(cb, bellhop, "oc", OPENCODE_DM_ROUTE)

    assert (
        cb(
            "--as",
            "sam",
            "away",
            "offline",
            "--until",
            "2026-11-15T12:30:00Z",
            clock="2026-11-15T12:00:00Z",
        ).code
        == 0
    )
    assert (
        cb(
            "--as",
            "oc",
            "away",
            "offline",
            "--until",
            "2026-11-15T12:30:00Z",
            clock="2026-11-15T12:00:00Z",
        ).code
        == 0
    )

    sam_payload = _direct(origin=FIRST_ORIGIN, recipient="studio/sam", ping="idle") | {
        "created_at": "2026-11-15T12:10:00Z",
        "body": "matching clock sam",
    }
    oc_payload = _direct(origin=SECOND_ORIGIN, recipient="studio/oc", ping="idle") | {
        "created_at": "2026-11-15T12:10:00Z",
        "body": "matching clock oc",
    }
    rita_idle = _direct(
        origin={"machine": "laptop", "id": "33333333333333333333333333333333"},
        recipient="studio/rita",
        ping="idle",
    ) | {"created_at": "2026-11-15T12:10:00Z", "body": "normal idle"}
    rita_silent = _direct(
        origin={"machine": "laptop", "id": "44444444444444444444444444444444"},
        recipient="studio/rita",
        ping="none",
    ) | {"created_at": "2026-11-15T12:11:00Z", "body": "normal silent"}

    _reply_direct(
        config, store, sam_payload, receiver_clock="2026-11-15T12:10:00Z", suffix="aa0000000001"
    )
    _reply_direct(
        config, store, sam_payload, receiver_clock="2026-11-15T12:10:00Z", suffix="aa0000000002"
    )
    _reply_direct(
        config, store, oc_payload, receiver_clock="2026-11-15T12:10:00Z", suffix="aa0000000003"
    )
    _reply_direct(
        config, store, rita_idle, receiver_clock="2026-11-15T12:10:00Z", suffix="aa0000000004"
    )
    _reply_direct(
        config, store, rita_silent, receiver_clock="2026-11-15T12:11:00Z", suffix="aa0000000005"
    )

    assert (
        cb("--as", "rita", "attention", "@laptop/alex", "mute", clock="2026-11-15T12:12:00Z").code
        == 0
    )
    rita_muted = _direct(
        origin={"machine": "laptop", "id": "55555555555555555555555555555555"},
        recipient="studio/rita",
        ping="idle",
    ) | {"created_at": "2026-11-15T12:13:00Z", "body": "muted dm"}
    _reply_direct(
        config, store, rita_muted, receiver_clock="2026-11-15T12:13:00Z", suffix="aa0000000006"
    )

    assert (
        cb(
            "--as", "sam", "thread", "cb_aa0000000001", "--unfollow", clock="2026-11-15T12:14:00Z"
        ).code
        == 0
    )
    sam_unfollowed = _direct(
        origin={"machine": "laptop", "id": "66666666666666666666666666666666"},
        recipient="studio/sam",
        ping="idle",
        parent=FIRST_ORIGIN,
    ) | {"created_at": "2026-11-15T12:15:00Z", "body": "unfollowed reply"}
    _reply_direct(
        config, store, sam_unfollowed, receiver_clock="2026-11-15T12:15:00Z", suffix="aa0000000007"
    )

    assert rows(
        "SELECT m.id, m.sender, m.body, m.created_at, m.parent_id, m.thread_id"
        " FROM messages AS m ORDER BY m.seq"
    ) == [
        (
            "cb_aa0000000001",
            "laptop/alex",
            "matching clock sam",
            "2026-11-15T12:10:00Z",
            None,
            None,
        ),
        ("cb_aa0000000003", "laptop/alex", "matching clock oc", "2026-11-15T12:10:00Z", None, None),
        ("cb_aa0000000004", "laptop/alex", "normal idle", "2026-11-15T12:10:00Z", None, None),
        ("cb_aa0000000005", "laptop/alex", "normal silent", "2026-11-15T12:11:00Z", None, None),
        ("cb_aa0000000006", "laptop/alex", "muted dm", "2026-11-15T12:13:00Z", None, None),
        (
            "cb_aa0000000007",
            "laptop/alex",
            "unfollowed reply",
            "2026-11-15T12:15:00Z",
            "cb_aa0000000001",
            "cb_aa0000000001",
        ),
    ]
    assert rows(
        "SELECT m.body, r.recipient, r.ping, r.ping_state"
        " FROM receipts AS r JOIN messages AS m ON m.id = r.message_id ORDER BY m.seq"
    ) == [
        ("matching clock sam", "sam", "hold", "pending"),
        ("matching clock oc", "oc", "none", None),
        ("normal idle", "rita", "idle", "pending"),
        ("normal silent", "rita", "none", None),
        ("muted dm", "rita", "none", None),
    ]


def test_paired_dm_evaluates_timed_away_at_receiver_clock_when_expired_in_transit(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", "sam-route"))
    _join_exact_opencode_dm(cb, bellhop, "oc", OPENCODE_DM_ROUTE)

    assert (
        cb(
            "--as",
            "sam",
            "away",
            "restarting",
            "--until",
            "2026-11-15T12:30:00Z",
            clock="2026-11-15T12:00:00Z",
        ).code
        == 0
    )
    assert (
        cb(
            "--as",
            "oc",
            "away",
            "restarting",
            "--until",
            "2026-11-15T12:30:00Z",
            clock="2026-11-15T12:00:00Z",
        ).code
        == 0
    )

    sam_delayed = _direct(origin=FIRST_ORIGIN, recipient="studio/sam", ping="idle") | {
        "created_at": "2026-11-15T12:10:00Z",
        "body": "delayed sam dm",
    }
    oc_boundary = _direct(origin=SECOND_ORIGIN, recipient="studio/oc", ping="idle") | {
        "created_at": "2026-11-15T12:12:00Z",
        "body": "boundary oc dm",
    }

    _reply_direct(
        config, store, sam_delayed, receiver_clock="2026-11-15T12:45:00Z", suffix="bb0000000001"
    )
    _reply_direct(
        config, store, sam_delayed, receiver_clock="2026-11-15T12:45:00Z", suffix="bb0000000002"
    )
    _reply_direct(
        config, store, oc_boundary, receiver_clock="2026-11-15T12:30:00Z", suffix="bb0000000003"
    )

    assert rows(
        "SELECT m.id, m.sender, m.body, m.created_at FROM messages AS m ORDER BY m.seq"
    ) == [
        ("cb_bb0000000001", "laptop/alex", "delayed sam dm", "2026-11-15T12:10:00Z"),
        ("cb_bb0000000003", "laptop/alex", "boundary oc dm", "2026-11-15T12:12:00Z"),
    ]
    assert rows(
        "SELECT m.body, r.recipient, r.ping, r.ping_state"
        " FROM receipts AS r JOIN messages AS m ON m.id = r.message_id ORDER BY m.seq"
    ) == [
        ("delayed sam dm", "sam", "idle", "pending"),
        ("boundary oc dm", "oc", "idle", "pending"),
    ]

    bellhop.respond(
        "send",
        {
            "schema_version": 1,
            "status": "ok",
            "warnings": [],
            "message": {
                "id": "bh_000000000001",
                "key": None,
                "sender": "callboard",
                "urgency": "idle",
                "state": "confirmed",
                "degraded_from": None,
                "route": "opencode-plugin",
                "detail": None,
                "created_at": CLOCK,
                "sent_at": CLOCK,
                "confirmed_at": CLOCK,
                "target": {
                    "kind": "session",
                    "agent": None,
                    "session_id": OPENCODE_DM_ROUTE,
                    "harness": "opencode",
                    "title": None,
                },
            },
        },
    )
    federation = load_config(config).federation
    assert federation is not None
    before = len(bellhop.calls())
    with closing(open_store(store)) as conn:
        sent, warnings = ring_remote_messages(
            conn, federation, caller_for(("bellhop",), os.environ, 20.0), "2026-11-15T12:45:00Z"
        )
    assert (sent, warnings) == (2, [])
    sends = [argv for argv in bellhop.calls()[before:] if argv[0] == "send"]
    by_target = {argv[-1] if argv[1] == "--session-only" else argv[1]: argv for argv in sends}
    assert sorted(by_target) == ["sam-route", OPENCODE_DM_ROUTE]
    assert by_target["sam-route"][by_target["sam-route"].index("--urgency") + 1] == "idle"
    assert by_target[OPENCODE_DM_ROUTE][1] == "--session-only"
    assert (
        by_target[OPENCODE_DM_ROUTE][by_target[OPENCODE_DM_ROUTE].index("--urgency") + 1] == "idle"
    )


def test_paired_dm_holds_or_suppresses_when_receiver_still_away_under_ahead_sender_clock(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", "sam-route"))
    _join_exact_opencode_dm(cb, bellhop, "oc", OPENCODE_DM_ROUTE)

    assert (
        cb(
            "--as",
            "sam",
            "away",
            "busy",
            "--until",
            "2026-11-15T12:30:00Z",
            clock="2026-11-15T12:00:00Z",
        ).code
        == 0
    )
    assert (
        cb(
            "--as",
            "oc",
            "away",
            "busy",
            "--until",
            "2026-11-15T12:30:00Z",
            clock="2026-11-15T12:00:00Z",
        ).code
        == 0
    )

    sam_ahead = _direct(origin=FIRST_ORIGIN, recipient="studio/sam", ping="now") | {
        "created_at": "2026-11-15T12:45:00Z",
        "body": "ahead clock sam",
    }
    oc_ahead = _direct(origin=SECOND_ORIGIN, recipient="studio/oc", ping="idle") | {
        "created_at": "2026-11-15T12:46:00Z",
        "body": "ahead clock oc",
    }
    sam_second = _direct(
        origin={"machine": "laptop", "id": "77777777777777777777777777777777"},
        recipient="studio/sam",
        ping="idle",
    ) | {"created_at": "2026-11-15T12:20:00Z", "body": "second arrival"}

    _reply_direct(
        config, store, sam_ahead, receiver_clock="2026-11-15T12:15:00Z", suffix="cc0000000001"
    )
    _reply_direct(
        config, store, oc_ahead, receiver_clock="2026-11-15T12:15:00Z", suffix="cc0000000002"
    )
    _reply_direct(
        config, store, sam_second, receiver_clock="2026-11-15T12:16:00Z", suffix="cc0000000003"
    )

    assert rows(
        "SELECT m.id, m.sender, m.body, m.created_at FROM messages AS m ORDER BY m.seq"
    ) == [
        ("cb_cc0000000001", "laptop/alex", "ahead clock sam", "2026-11-15T12:45:00Z"),
        ("cb_cc0000000002", "laptop/alex", "ahead clock oc", "2026-11-15T12:46:00Z"),
        ("cb_cc0000000003", "laptop/alex", "second arrival", "2026-11-15T12:20:00Z"),
    ]
    assert rows(
        "SELECT m.body, r.recipient, r.ping, r.ping_state"
        " FROM receipts AS r JOIN messages AS m ON m.id = r.message_id ORDER BY m.seq"
    ) == [
        ("ahead clock sam", "sam", "hold", "pending"),
        ("ahead clock oc", "oc", "none", None),
        ("second arrival", "sam", "hold", "pending"),
    ]

    bellhop.replay("send", "send-confirmed.json")
    federation = load_config(config).federation
    assert federation is not None
    before = len(bellhop.calls())
    with closing(open_store(store)) as conn:
        sent, warnings = ring_remote_messages(
            conn, federation, caller_for(("bellhop",), os.environ, 20.0), "2026-11-15T12:16:00Z"
        )
    assert (sent, warnings) == (2, [])
    sends = [argv for argv in bellhop.calls()[before:] if argv[0] == "send"]
    assert [(argv[1], argv[argv.index("--urgency") + 1]) for argv in sends] == [
        ("sam-route", "hold"),
        ("sam-route", "hold"),
    ]


def test_paired_dm_receive_cli_evaluates_timed_away_at_wall_clock(cb: Callboard) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", "sam-route"), ("rita", "rita-route"))

    now_utc = datetime.now(UTC)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    until_future = (now_utc + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ahead_author = (now_utc + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    past_start = (now_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    past_until = (now_utc - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    delayed_author = (now_utc - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")

    assert cb("--as", "sam", "away", "busy", "--until", until_future, clock=now_iso).code == 0
    assert cb("--as", "rita", "away", "old", "--until", past_until, clock=past_start).code == 0

    _accepted(
        store,
        config,
        _direct(origin=FIRST_ORIGIN, recipient="studio/sam", ping="idle")
        | {"created_at": ahead_author, "body": "cli ahead"},
    )
    _accepted(
        store,
        config,
        _direct(origin=SECOND_ORIGIN, recipient="studio/rita", ping="idle")
        | {"created_at": delayed_author, "body": "cli expired"},
    )

    assert rows(
        "SELECT m.body, m.created_at, r.recipient, r.ping, r.ping_state"
        " FROM receipts AS r JOIN messages AS m ON m.id = r.message_id ORDER BY m.seq"
    ) == [
        ("cli ahead", ahead_author, "sam", "hold", "pending"),
        ("cli expired", delayed_author, "rita", "idle", "pending"),
    ]


def _dm_origin(index: int) -> dict[str, str]:
    return {"machine": "laptop", "id": f"{index:032x}"}


def _ring_pending(config_path_: Path, store: Path, bellhop: FakeBellhop) -> list[tuple[str, str]]:
    bellhop.replay("send", "send-confirmed.json")
    federation = load_config(config_path_).federation
    assert federation is not None
    before = len(bellhop.calls())
    with closing(open_store(store)) as conn:
        sent, warnings = ring_remote_messages(
            conn, federation, caller_for(("bellhop",), os.environ, 20.0), CLOCK
        )
    assert warnings == []
    sends = [argv for argv in bellhop.calls()[before:] if argv[0] == "send"]
    assert sent == len(sends)
    return sorted((argv[1], argv[argv.index("--urgency") + 1]) for argv in sends)


def test_paired_dm_mentions_attention_and_downstream_rings(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", "sam-route"), ("rita", "rita-route"), ("lin", "lin-route"))
    with closing(open_store(store)) as conn:
        pin_machine(conn, "studio")
        replace_peer_snapshot(
            conn, "laptop", (RosterEntry("alex", "human"), RosterEntry("sam", "human")), CLOCK
        )

    assert cb("--as", "sam", "attention", "@laptop/alex", "mentions").code == 0
    assert cb("--as", "sam", "attention", "@laptop/sam", "mentions").code == 0
    assert cb("--as", "lin", "attention", "@laptop/alex", "mute").code == 0

    cases: list[tuple[str, str, str, Notification, str, str | None]] = [
        ("studio/rita", "laptop/alex", "ordinary without mention", "idle", "idle", "pending"),
        ("studio/sam", "laptop/alex", "mentions-only without mention", "idle", "none", None),
        ("studio/sam", "laptop/alex", "ping @sam bare", "idle", "idle", "pending"),
        ("studio/sam", "laptop/alex", "ping @studio/sam qualified", "idle", "idle", "pending"),
        ("studio/sam", "laptop/alex", "wrong machine @other/sam", "idle", "none", None),
        ("studio/sam", "laptop/alex", "sender machine @laptop/sam", "idle", "none", None),
        ("studio/sam", "laptop/alex", "other participant @studio/rita", "idle", "none", None),
        ("studio/sam", "laptop/sam", "same-name bare @sam", "idle", "idle", "pending"),
        ("studio/sam", "laptop/sam", "same-name qualified @studio/sam", "idle", "idle", "pending"),
        ("studio/sam", "laptop/sam", "same-name sender @laptop/sam", "idle", "none", None),
        ("studio/lin", "laptop/alex", "muted @studio/lin", "idle", "none", None),
        ("studio/sam", "laptop/alex", "silenced @studio/sam", "none", "none", None),
        ("studio/sam", "laptop/alex", "silenced bare @sam", "none", "none", None),
    ]
    for index, (recipient, sender, body, ping, _, _) in enumerate(cases, start=1):
        payload = _direct(origin=_dm_origin(index), recipient=recipient, ping=ping) | {
            "sender": sender,
            "body": body,
        }
        _reply_direct(config, store, payload, receiver_clock=CLOCK, suffix=f"dd{index:010x}")

    assert rows(
        "SELECT m.body, r.recipient, r.ping, r.ping_state"
        " FROM receipts AS r JOIN messages AS m ON m.id = r.message_id ORDER BY m.seq"
    ) == [
        (body, recipient.partition("/")[2], expected_ping, expected_state)
        for recipient, _, body, _, expected_ping, expected_state in cases
    ]
    assert rows("SELECT message_id, handle FROM mentions") == []

    rung = _ring_pending(config, store, bellhop)
    assert rung == sorted(
        [
            ("rita-route", "idle"),
            ("sam-route", "idle"),
            ("sam-route", "idle"),
            ("sam-route", "idle"),
            ("sam-route", "idle"),
        ]
    )


@pytest.mark.parametrize(
    ("recipient_handle", "body", "expected_ping"),
    [
        ("sam", "hi @studio/sam, check this", "idle"),
        ("sam", "check (@studio/sam).", "idle"),
        ("sam", "@studio/sam- thanks", "idle"),
        ("sam", "@studio/sam_, ok", "idle"),
        ("sam", "@sam- thanks", "idle"),
        ("sam", "@sam_, ok", "idle"),
        ("sam", "@studio/sam\u2019s turn", "idle"),
        ("re-view-", "ping @studio/re-view- now", "idle"),
        ("re-view-", "ping @re-view- now", "idle"),
        ("sam", "mail a@studio/sam", "none"),
        ("sam", "path foo/@studio/sam", "none"),
        ("sam", "extra @studio/sam/extra", "none"),
        ("sam", "suffix @studio/samX", "none"),
        ("sam", "unicode @studio/sam-é", "none"),
        ("sam", "upper @Studio/sam", "none"),
        ("sam", "slash @sam/", "none"),
    ],
)
def test_paired_dm_mentions_punctuation_and_non_matches(
    cb: Callboard,
    bellhop: FakeBellhop,
    recipient_handle: str,
    body: str,
    expected_ping: str,
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    route = f"{recipient_handle}-route"
    seed((recipient_handle, route))
    with closing(open_store(store)) as conn:
        pin_machine(conn, "studio")
        replace_peer_snapshot(conn, "laptop", (RosterEntry("alex", "human"),), CLOCK)

    assert cb("--as", recipient_handle, "attention", "@laptop/alex", "mentions").code == 0

    payload = _direct(origin=_dm_origin(1), recipient=f"studio/{recipient_handle}", ping="idle") | {
        "body": body
    }
    _reply_direct(config, store, payload, receiver_clock=CLOCK, suffix="ee0000000001")

    expected_state = "pending" if expected_ping == "idle" else None
    assert rows("SELECT r.recipient, r.ping, r.ping_state FROM receipts AS r") == [
        (recipient_handle, expected_ping, expected_state)
    ]
    assert rows("SELECT message_id, handle FROM mentions") == []

    rung = _ring_pending(config, store, bellhop)
    assert rung == ([(route, "idle")] if expected_ping == "idle" else [])


def test_paired_dm_mentions_machine_name_prefix_collisions(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("laptop", "laptop-route"), ("studio", "studio-route"))
    with closing(open_store(store)) as conn:
        pin_machine(conn, "studio")
        replace_peer_snapshot(conn, "laptop", (RosterEntry("alex", "human"),), CLOCK)

    assert cb("--as", "laptop", "attention", "@laptop/alex", "mentions").code == 0
    assert cb("--as", "studio", "attention", "@laptop/alex", "mentions").code == 0

    _reply_direct(
        config,
        store,
        _direct(origin=_dm_origin(1), recipient="studio/laptop", ping="idle")
        | {"body": "root laptop"},
        receiver_clock=CLOCK,
        suffix="ff0000000001",
    )
    _reply_direct(
        config,
        store,
        _direct(origin=_dm_origin(2), recipient="studio/studio", ping="idle")
        | {"body": "root studio"},
        receiver_clock=CLOCK,
        suffix="ff0000000002",
    )
    assert cb("--as", "laptop", "thread", "cb_ff0000000001", "--unfollow").code == 0
    assert cb("--as", "studio", "thread", "cb_ff0000000002", "--unfollow").code == 0

    top_level: list[tuple[str, str, str, str | None]] = [
        ("studio/laptop", "prefix @laptop/alex must not match", "none", None),
        ("studio/laptop", "exact @studio/laptop matches", "idle", "pending"),
        ("studio/laptop", "bare @laptop matches", "idle", "pending"),
        ("studio/studio", "local prefix @studio/alex must not match", "none", None),
        ("studio/studio", "exact @studio/studio matches", "idle", "pending"),
        ("studio/studio", "bare @studio matches", "idle", "pending"),
    ]
    seq = 3
    for recipient, body, _, _ in top_level:
        _reply_direct(
            config,
            store,
            _direct(origin=_dm_origin(seq), recipient=recipient, ping="idle") | {"body": body},
            receiver_clock=CLOCK,
            suffix=f"ff{seq:010x}",
        )
        seq += 1

    thread_replies: list[tuple[str, Mapping[str, str], str]] = [
        ("studio/laptop", _dm_origin(1), "reply prefix @laptop/alex"),
        ("studio/laptop", _dm_origin(1), "reply exact @studio/laptop"),
        ("studio/studio", _dm_origin(2), "reply local prefix @studio/alex"),
        ("studio/studio", _dm_origin(2), "reply exact @studio/studio"),
    ]
    for recipient, parent, body in thread_replies:
        _reply_direct(
            config,
            store,
            _direct(origin=_dm_origin(seq), recipient=recipient, ping="idle", parent=parent)
            | {"body": body},
            receiver_clock=CLOCK,
            suffix=f"ff{seq:010x}",
        )
        seq += 1

    assert rows(
        "SELECT m.body, r.recipient, r.ping, r.ping_state"
        " FROM receipts AS r JOIN messages AS m ON m.id = r.message_id ORDER BY m.seq"
    ) == [
        ("root laptop", "laptop", "none", None),
        ("root studio", "studio", "none", None),
        ("prefix @laptop/alex must not match", "laptop", "none", None),
        ("exact @studio/laptop matches", "laptop", "idle", "pending"),
        ("bare @laptop matches", "laptop", "idle", "pending"),
        ("local prefix @studio/alex must not match", "studio", "none", None),
        ("exact @studio/studio matches", "studio", "idle", "pending"),
        ("bare @studio matches", "studio", "idle", "pending"),
        ("reply exact @studio/laptop", "laptop", "idle", "pending"),
        ("reply exact @studio/studio", "studio", "idle", "pending"),
    ]
    assert rows("SELECT message_id, handle FROM mentions") == []

    rung = _ring_pending(config, store, bellhop)
    assert rung == sorted(
        [
            ("laptop-route", "idle"),
            ("laptop-route", "idle"),
            ("studio-route", "idle"),
            ("studio-route", "idle"),
            ("laptop-route", "idle"),
            ("studio-route", "idle"),
        ]
    )


def test_paired_dm_unfollowed_thread_reply_mentions_and_no_implicit_follow(
    cb: Callboard, bellhop: FakeBellhop
) -> None:
    config = _config("studio", "laptop")
    store = store_path(os.environ).resolve()
    seed(("sam", "sam-route"))
    with closing(open_store(store)) as conn:
        pin_machine(conn, "studio")
        replace_peer_snapshot(conn, "laptop", (RosterEntry("alex", "human"),), CLOCK)

    root_origin = _dm_origin(1)
    _reply_direct(
        config,
        store,
        _direct(origin=root_origin, recipient="studio/sam", ping="idle") | {"body": "thread root"},
        receiver_clock=CLOCK,
        suffix="ab0000000001",
    )
    assert _ring_pending(config, store, bellhop) == [("sam-route", "idle")]
    assert cb("--as", "sam", "thread", "cb_ab0000000001", "--unfollow").code == 0

    replies: list[tuple[str, Notification]] = [
        ("unfollowed without mention", "idle"),
        ("unfollowed wrong machine @other/sam", "idle"),
        ("unfollowed sender machine @laptop/sam", "idle"),
        ("unfollowed other participant @studio/rita", "idle"),
        ("unfollowed qualified @studio/sam", "idle"),
        ("unfollowed bare @sam", "idle"),
        ("unfollowed qualified silenced @studio/sam", "none"),
        ("unfollowed follow-up without mention", "idle"),
    ]
    for index, (body, ping) in enumerate(replies, start=2):
        _reply_direct(
            config,
            store,
            _direct(origin=_dm_origin(index), recipient="studio/sam", ping=ping, parent=root_origin)
            | {"body": body},
            receiver_clock=CLOCK,
            suffix=f"ab{index:010x}",
        )

    assert rows(
        "SELECT m.body, r.recipient, r.ping, r.ping_state"
        " FROM receipts AS r JOIN messages AS m ON m.id = r.message_id ORDER BY m.seq"
    ) == [
        ("thread root", "sam", "idle", "confirmed"),
        ("unfollowed qualified @studio/sam", "sam", "idle", "pending"),
        ("unfollowed bare @sam", "sam", "idle", "pending"),
        ("unfollowed qualified silenced @studio/sam", "sam", "none", None),
    ]
    assert rows("SELECT thread_id, handle, follows FROM thread_follows") == [
        ("cb_ab0000000001", "sam", 0)
    ]
    assert rows("SELECT message_id, handle FROM mentions") == []

    rung = _ring_pending(config, store, bellhop)
    assert rung == [
        ("sam-route", "idle"),
        ("sam-route", "idle"),
    ]
