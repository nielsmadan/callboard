import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from callboard.group_wire import GROUP_SUBMIT
from callboard.transport import (
    DIRECTORY,
    ExchangeError,
    _ssh,
    decode_response,
    encode_request,
    exchange,
    ssh_argv,
)
from federation_ssh import LOCAL_ADDRESS, SshHost, SshNetwork
from helpers import FAKES

INSTALLED = os.environ.get("CALLBOARD_TEST_INSTALLED")


def _cli_json(host: SshHost, *args: str) -> dict[str, Any]:
    result = host.run(*args, "--json")
    assert result.returncode == 0, result.stderr.decode()
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def _eventually[T](read: Callable[[], T], ready: Callable[[T], bool]) -> T:
    deadline = time.monotonic() + 15
    while True:
        outcome = read()
        if ready(outcome):
            return outcome
        assert time.monotonic() < deadline, outcome
        time.sleep(0.1)


@contextmanager
def _installed_worker(host: SshHost, program: Path) -> Iterator[None]:
    env = host.env
    env.pop("PYTHONPATH")
    log = host.root / "worker.log"
    with (
        log.open("wb") as output,
        subprocess.Popen(
            [
                program,
                "federation",
                "worker",
                "--config",
                host.config,
                "--store",
                host.store,
                "--bellhop",
                FAKES / "bellhop",
            ],
            cwd="/",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as process,
    ):
        try:
            _eventually(lambda: log.read_text(encoding="utf-8"), lambda s: "worker started" in s)
            yield
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    assert process.wait(timeout=5) == 0
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    raise


def test_two_installed_workers_deliver_after_restart_with_rendered_keys(
    ssh_network: SshNetwork,
) -> None:
    if INSTALLED is None:
        pytest.skip("set CALLBOARD_TEST_INSTALLED to the disposable wheel entry point")
    program = ssh_network.root / '''callboard $HOME's "installed program"'''
    shutil.copyfile(Path(INSTALLED), program)
    program.chmod(0o700)
    laptop, studio = (ssh_network.host(name) for name in ("laptop", "studio"))
    forward = ssh_network.connect(laptop, studio)
    backward = ssh_network.connect(studio, laptop)

    def call(host: SshHost, *args: str) -> dict[str, Any]:
        result = host.run(*args, "--json", program=program)
        assert result.returncode == 0, result.stderr.decode()
        payload = json.loads(result.stdout)
        assert isinstance(payload, dict)
        return payload

    for host, caller, key in (
        (studio, laptop.machine, forward.identity_file.with_suffix(".pub")),
        (laptop, studio.machine, backward.identity_file.with_suffix(".pub")),
    ):
        authorized = host.run(
            "federation",
            "authorized-key",
            caller,
            "--program",
            str(program),
            "--public-key",
            str(key),
            program=program,
        )
        assert authorized.returncode == 0, authorized.stderr.decode()
        (host.root / "authorized_keys").write_bytes(authorized.stdout)

    call(laptop, "join", "alex", "--human")
    call(studio, "join", "alex")
    with _installed_worker(laptop, program):
        _eventually(
            lambda: call(laptop, "--as", "alex", "who"),
            lambda value: (
                value["peers"][0]["participants"] == [{"handle": "studio/alex", "kind": "agent"}]
            ),
        )
    body = "body goes in the peer inbox"
    sent = call(laptop, "--as", "alex", "dm", "studio/alex", body, "--now")["message"]
    assert sent["receipts"][0]["delivery"]["state"] == "queued"
    with _installed_worker(laptop, program), _installed_worker(studio, program):
        _eventually(
            lambda: call(studio, "--as", "alex", "inbox"),
            lambda value: bool(value["conversations"]),
        )
        (received,) = call(studio, "--as", "alex", "history", "@laptop/alex")["messages"]
        assert (received["body"], received["sender"]) == (body, "laptop/alex")
        remote_id = received["id"]
        log = studio.root / "bells.jsonl"

        def notices() -> list[dict[str, Any]]:
            return [
                entry
                for line in log.read_text(encoding="utf-8").splitlines()
                if (entry := json.loads(line))["argv"][0] == "send"
            ]

        (notice,) = _eventually(notices, bool)
        assert notice["stdin"] == (
            f"callboard {remote_id} remote dm from laptop/alex; read: callboard read {remote_id}"
        )
        args = notice["argv"]
        assert args[args.index("--urgency") + 1] == "idle"
        call(studio, "--as", "alex", "read", remote_id)
        ack = _eventually(
            lambda: call(laptop, "--as", "alex", "receipts", sent["id"])["receipts"][0],
            lambda receipt: bool(receipt["read_at"]),
        )
        assert ack["delivery"]["state"] == "received"


def test_directory_exchange_over_disposable_sshd_with_dial_fallback(
    ssh_network: SshNetwork,
) -> None:
    laptop, studio = (ssh_network.host(name) for name in ("laptop", "studio"))
    ssh_network.connect(laptop, studio, addresses=("127.0.0.2", LOCAL_ADDRESS))
    ssh_network.connect(studio, laptop)
    for host, args in (
        (laptop, ("join", "alex", "--human")),
        (studio, ("join", "alex", "--human")),
        (studio, ("join", "tester")),
        (laptop, ("federation", "sync", "studio")),
        (studio, ("federation", "sync", "laptop")),
    ):
        result = host.run(*args)
        assert result.returncode == 0, result.stderr.decode()
    local = laptop.run("who", "--as", "alex", "--json")
    remote = studio.run("who", "--as", "alex", "--json")
    assert (local.returncode, remote.returncode) == (0, 0)
    left, right = json.loads(local.stdout)["peers"][0], json.loads(remote.stdout)["peers"][0]
    assert (left["name"], left["participants"]) == (
        "studio",
        [
            {"handle": "studio/alex", "kind": "human"},
            {"handle": "studio/tester", "kind": "agent"},
        ],
    )
    assert (right["name"], right["participants"]) == (
        "laptop",
        [{"handle": "laptop/alex", "kind": "human"}],
    )
    assert left["last_refresh"] and right["last_refresh"]


def test_real_ssh_forced_command_binds_peer_and_refuses_a_replaced_marker(
    ssh_network: SshNetwork,
) -> None:
    laptop, studio = (ssh_network.host(name) for name in ("laptop", "studio"))
    peer = ssh_network.connect(laptop, studio)
    ssh_network.connect(studio, laptop)
    with pytest.raises(ExchangeError) as spoof:
        exchange(peer, "other", DIRECTORY, {})
    assert (spoof.value.kind, spoof.value.code) == ("rejected", "invalid_request")
    argv = ssh_argv(peer, LOCAL_ADDRESS)
    result = _ssh(
        [*argv[:-1], "alternate-marker"],
        encode_request("laptop", DIRECTORY, {}),
        time.monotonic() + 5,
    )
    assert (result.status, result.response) == (1, b"")
    assert b"callboard: federation request refused" in result.diagnostics


def test_real_ssh_rejects_unpaired_keys_and_host_pin_changes(ssh_network: SshNetwork) -> None:
    laptop, studio = (ssh_network.host(name) for name in ("laptop", "studio"))
    peer = ssh_network.connect(laptop, studio)
    ssh_network.connect(studio, laptop)
    stranger = laptop.root / "unpaired_key"
    ssh_network.make_key(stranger)
    with pytest.raises(ExchangeError) as unpaired:
        exchange(replace(peer, identity_file=stranger), "laptop", DIRECTORY, {})
    assert unpaired.value.kind == "ssh"
    actual = peer.known_hosts_file.read_text(encoding="utf-8")
    wrong = (laptop.root / "host_key.pub").read_text(encoding="utf-8")
    peer.known_hosts_file.write_text(f"studio {wrong}", encoding="utf-8")
    with pytest.raises(ExchangeError) as pin:
        exchange(peer, "laptop", DIRECTORY, {})
    assert pin.value.kind == "ssh"
    peer.known_hosts_file.write_text(actual, encoding="utf-8")
    assert exchange(peer, "laptop", DIRECTORY, {}) == {"roster": []}


def test_real_ssh_refuses_previously_authorized_keys_after_config_revocation(
    ssh_network: SshNetwork,
) -> None:
    laptop, studio = (ssh_network.host(name) for name in ("laptop", "studio"))
    peer = ssh_network.connect(laptop, studio)
    ssh_network.connect(studio, laptop)
    request = encode_request("laptop", DIRECTORY, {})
    argv = ssh_argv(peer, LOCAL_ADDRESS)
    first = _ssh(argv, request, time.monotonic() + 5)
    assert first.status == 0
    assert decode_response(first.response, "studio") == {"roster": []}
    studio.config.write_text('[federation]\nmachine = "studio"\n', encoding="utf-8")
    revoked = _ssh(argv, request, time.monotonic() + 5)
    assert (revoked.status, revoked.response) == (1, b"")
    assert b"callboard: federation request refused" in revoked.diagnostics


def test_two_way_dm_replies_and_read_receipts_over_disposable_ssh(
    ssh_network: SshNetwork,
) -> None:
    laptop, studio = (ssh_network.host(name) for name in ("laptop", "studio"))
    ssh_network.connect(laptop, studio, allow_wake=True, allow_interrupt=True)
    ssh_network.connect(studio, laptop)
    _cli_json(laptop, "join", "alex", "--human")
    _cli_json(studio, "join", "alex")
    _cli_json(laptop, "federation", "sync", "studio")
    first = _cli_json(laptop, "--as", "alex", "dm", "studio/alex", "first message", "--now")
    first_id = first["message"]["id"]
    assert first["message"]["receipts"][0]["delivery"]["state"] == "queued"
    child = _cli_json(
        laptop,
        "--as",
        "alex",
        "dm",
        "studio/alex",
        "second message",
        "--reply-to",
        first_id,
        "--no-ping",
    )["message"]

    original_config = laptop.config.read_text(encoding="utf-8")
    laptop.config.write_text(original_config.replace(LOCAL_ADDRESS, "127.0.0.2"), encoding="utf-8")
    offline = laptop.run("federation", "sync", "studio", "--json")
    assert offline.returncode == 1
    assert json.loads(offline.stdout)["peers"][0]["outbox"]["queued"] == 2
    laptop.config.write_text(original_config, encoding="utf-8")
    sent = _cli_json(laptop, "federation", "sync", "studio")["peers"][0]["outbox"]
    assert sent == {"completed": 2, "failed": 0, "queued": 0}
    outgoing = _cli_json(laptop, "--as", "alex", "receipts", first_id)["receipts"][0]
    assert (outgoing["delivery"]["state"], outgoing["read_at"]) == ("received", None)

    history = _cli_json(studio, "--as", "alex", "history", "@laptop/alex")["messages"]
    first_copy, child_copy = history
    assert first_copy["id"] != first_id
    assert (first_copy["sender"], first_copy["body"]) == ("laptop/alex", "first message")
    assert (child_copy["body"], child_copy["parent_id"]) == ("second message", first_copy["id"])
    assert _cli_json(studio, "federation", "sync", "laptop")["notifications"] == 1
    assert _cli_json(studio, "--as", "alex", "inbox")["conversations"][0]["unread"] == 2
    bell_log = (studio.root / "bells.jsonl").read_text(encoding="utf-8")
    entries = [json.loads(line) for line in bell_log.splitlines()]
    (ring,) = [entry for entry in entries if entry["argv"][0] == "send"]
    assert ring["argv"][:5] == ["send", "enki", "--urgency", "idle", "--or-hold"]
    assert ring["stdin"] == (
        f"callboard {first_copy['id']} remote dm from laptop/alex;"
        f" read: callboard read {first_copy['id']}"
    )
    peek = _cli_json(studio, "--as", "alex", "read", "@laptop/alex", "--peek")
    assert [item["id"] for item in peek["messages"]] == [first_copy["id"], child_copy["id"]]
    assert _cli_json(studio, "--as", "alex", "inbox")["conversations"][0]["unread"] == 2
    _cli_json(studio, "--as", "alex", "read", "@laptop/alex")
    reply_id = _cli_json(
        studio,
        "--as",
        "alex",
        "dm",
        "laptop/alex",
        "put it together",
        "--reply-to",
        first_copy["id"],
        "--no-ping",
    )["message"]["id"]
    assert _cli_json(studio, "federation", "sync", "laptop")["peers"][0]["outbox"]["completed"] == 3

    for message_id in (first_id, child["id"]):
        recipient = _cli_json(laptop, "--as", "alex", "receipts", message_id)["receipts"][0]
        assert recipient["read_at"] is not None
    returned = _cli_json(laptop, "--as", "alex", "read", "@studio/alex")["messages"]
    (reply,) = returned
    assert (reply["sender"], reply["parent_id"], reply["body"]) == (
        "studio/alex",
        first_id,
        "put it together",
    )
    assert _cli_json(laptop, "federation", "sync", "studio")["peers"][0]["outbox"]["completed"] == 1
    remote_receipt = _cli_json(studio, "--as", "alex", "receipts", reply_id)["receipts"][0]
    assert remote_receipt["read_at"] is not None


def test_mixed_group_uses_its_home_to_relay_to_two_unpaired_peers(
    ssh_network: SshNetwork,
) -> None:
    laptop, studio, shed = (ssh_network.host(host) for host in ("laptop", "studio", "shed"))
    ssh_network.connect(laptop, studio)
    studio_home = ssh_network.connect(studio, laptop)
    ssh_network.connect(laptop, shed)
    ssh_network.connect(shed, laptop)
    for host in (laptop, studio, shed):
        _cli_json(host, "join", "alex", "--human")
    _cli_json(shed, "join", "guest", "--human")
    _cli_json(laptop, "federation", "sync")
    _cli_json(
        laptop, "--as", "alex", "group", "create", "release", "--members", "studio/alex,shed/alex"
    )
    first_body = "@studio/alex first"
    note = _cli_json(laptop, "--as", "alex", "group", "send", "release", first_body)["message"]
    _cli_json(laptop, "federation", "sync")

    home_ref = "group:release"
    peer_ref = "group:laptop/release"
    (parent,) = _cli_json(studio, "--as", "alex", "history", peer_ref)["messages"]
    assert (parent["body"], parent["sender"]) == (first_body, "laptop/alex")
    assert _cli_json(studio, "--as", "alex", "inbox")["conversations"][0]["mentions"] == 1
    _cli_json(laptop, "--as", "alex", "group", "add", "release", "shed/guest")
    config = studio.config.read_text(encoding="utf-8")
    studio.config.write_text(config.replace(LOCAL_ADDRESS, "127.0.0.2"), encoding="utf-8")
    reply_body = "@alex @shed/alex approved review\n@dataclass and @package/name"
    post = _cli_json(
        studio,
        "--as",
        "alex",
        "group",
        "send",
        "laptop/release",
        reply_body,
        "--reply-to",
        parent["id"],
    )["message"]
    assert post["submission"]["state"] == "queued"
    pending = _cli_json(studio, "--as", "alex", "history", peer_ref)["messages"][-1]
    assert (pending["id"], pending["body"]) == (post["id"], reply_body)
    offline = studio.run("federation", "sync", "--json")
    assert offline.returncode == 1
    assert json.loads(offline.stdout)["peers"][0]["outbox"]["queued"] == 1
    studio.config.write_text(config, encoding="utf-8")

    with closing(sqlite3.connect(studio.store)) as conn:
        (queued,) = conn.execute(
            "SELECT payload FROM federation_outbox WHERE operation = ?", (GROUP_SUBMIT,)
        ).fetchone()
    request = json.loads(queued)
    assert request["post"]["body"] == reply_body
    exchange(studio_home, "studio", GROUP_SUBMIT, request)
    _cli_json(studio, "federation", "sync")
    history = _cli_json(laptop, "--as", "alex", "history", home_ref)["messages"]
    assert [item["body"] for item in history] == [first_body, reply_body]
    assert history[0]["id"] == note["id"]

    _cli_json(laptop, "federation", "sync")
    _cli_json(laptop, "federation", "sync", "studio")
    reply = _cli_json(studio, "--as", "alex", "history", peer_ref)["messages"][-1]
    assert (reply["id"], reply["submission"]["state"]) == (post["id"], "received")
    assert reply["body"] == reply_body
    original, copy = _cli_json(shed, "--as", "alex", "history", peer_ref)["messages"]
    (guest_copy,) = _cli_json(shed, "--as", "guest", "history", peer_ref)["messages"]
    assert (copy["body"], copy["sender"], copy["parent_id"]) == (
        reply_body,
        "studio/alex",
        original["id"],
    )
    assert guest_copy["id"] == copy["id"]
    assert guest_copy["parent_id"] is None
    assert _cli_json(shed, "--as", "alex", "inbox")["conversations"][0]["mentions"] == 1
    assert _cli_json(shed, "--as", "guest", "inbox")["conversations"][0]["mentions"] == 0
    _cli_json(shed, "--as", "alex", "read", copy["id"])
    _cli_json(shed, "federation", "sync")
    _cli_json(laptop, "federation", "sync", "studio")
    receipts = _cli_json(studio, "--as", "alex", "receipts", reply["id"])["receipts"]
    assert next(row for row in receipts if row["recipient"] == "shed/alex")["read_at"]
    who = _cli_json(studio, "--as", "alex", "who")
    assert [entry["name"] for entry in who["peers"]] == ["laptop"]
