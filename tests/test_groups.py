import itertools
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from callboard.bellhop_client import Caller, Reply
from callboard.cli.admin import Seams, file_identity, json_formats, open_watched, stream
from callboard.cli.dispatch import run
from callboard.cli.federation import _reply
from callboard.config import Config, Federation, Peer, load_config
from callboard.conversations import group_info, list_groups
from callboard.errors import CallboardError
from callboard.federation_store import DeliveryKey, Work, next_work, report_group_delivery
from callboard.federation_wire import READ_ACK, Origin
from callboard.group_wire import (
    GROUP_CHANGE,
    GROUP_EDIT,
    GROUP_EVENT,
    GROUP_MEMBERSHIP,
    GROUP_METADATA,
    GROUP_READ,
    GROUP_REPORT,
    GROUP_SUBMIT,
    GroupEdit,
    GroupKey,
    GroupMetadata,
    GroupReport,
)
from callboard.groups import (
    GroupReceiver,
    MembershipRequest,
    MembershipResult,
    change_group,
    receive_group,
)
from callboard.models import Delivery, RosterEntry, Runtime
from callboard.observe import batch, status_changes
from callboard.paths import attachments_dir, config_path, store_path
from callboard.security import ScreenResult
from callboard.store import (
    MIGRATIONS,
    Session,
    connect,
    join_participant,
    migrate,
    open_readonly,
    open_store,
    replace_peer_snapshot,
    schema_version,
)
from callboard.transport import (
    ExchangeError,
    Request,
    decode_response,
    encode_refusal,
    encode_request,
)
from helpers import CLOCK, FAKES, Result

LOCAL = "group:ops"
REMOTE = "group:laptop/ops"


@dataclass(frozen=True)
class Machine:
    name: str
    runtime: Runtime
    capture: pytest.CaptureFixture[str]

    @property
    def config(self) -> Path:
        return config_path(self.runtime.env)

    @property
    def store(self) -> Path:
        return store_path(self.runtime.env)

    def call(self, *argv: str) -> Result:
        code = run([*argv, "--json"], self.runtime)
        out, err = self.capture.readouterr()
        return Result(code, out, err)

    def ok(self, *argv: str) -> dict[str, Any]:
        result = self.call(*argv)
        assert result.code == 0, result
        return result.json()

    def as_(self, actor: str, *argv: str) -> dict[str, Any]:
        return self.ok("--as", actor, *argv)

    def history(self, actor: str, ref: str = REMOTE) -> list[dict[str, Any]]:
        history: list[dict[str, Any]] = self.as_(actor, "history", ref)["messages"]
        return history

    def thread(self, actor: str, message_id: str) -> list[dict[str, Any]]:
        thread: list[dict[str, Any]] = self.as_(actor, "thread", message_id, "--peek")["messages"]
        return thread

    def join(self, handle: str, route: str | None = None) -> None:
        with closing(open_store(self.store)) as conn:
            join_participant(conn, handle, "agent" if route else "human", route, CLOCK)

    def rows(self, query: str, *params: object) -> list[tuple[Any, ...]]:
        with closing(open_store(self.store)) as conn:
            return [tuple(row) for row in conn.execute(query, params)]


@dataclass(frozen=True)
class Frame:
    src: str
    dst: str
    request: Request


class Network:
    def __init__(self, home: Machine, *peers: Machine) -> None:
        self.nodes = {node.name: node for node in (home, *peers)}
        self.frames: list[Frame] = []
        self.offline: set[str] = set()
        self.lose_next_ack: str | None = None

    def apply(self, src: str, dst: str, request: Request) -> dict[str, object]:
        node = self.nodes[dst]
        config = load_config(node.config)
        fed = config.federation
        assert fed is not None
        if src not in {peer.name for peer in fed.peers}:
            raise ExchangeError("ssh", "unpaired")
        frame = encode_request(src, request.operation, request.payload)
        return decode_response(_reply(frame, src, config, node.store, node.runtime), dst)

    def exchange(
        self,
        peer: Peer,
        source: str,
        operation: str,
        payload: Mapping[str, object],
        **_options: object,
    ) -> dict[str, object]:
        if {source, peer.name} & self.offline:
            raise ExchangeError("dial", "host offline")
        request = Request(operation, dict(payload))
        self.frames.append(Frame(source, peer.name, request))
        reply = self.apply(source, peer.name, request)
        if self.lose_next_ack == operation:
            self.lose_next_ack = None
            raise ExchangeError("dial", "reply lost after commit")
        return reply

    def queued(self, source: Machine, operation: str) -> list[Request]:
        return [
            Request(operation, json.loads(payload))
            for (payload,) in source.rows(
                "SELECT payload FROM federation_outbox WHERE operation = ? ORDER BY seq",
                operation,
            )
        ]


@pytest.fixture
def nodes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[Network, Machine, Machine, Machine]:
    counter = itertools.count(1)

    def node(name: str, *peers: str) -> Machine:
        root = tmp_path.resolve() / name
        env = {
            "HOME": str(root),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "PATH": os.pathsep.join((str(FAKES), str(Path(sys.executable).parent), os.defpath)),
            "FAKE_BELLHOP_LOG": str(root / "bell.jsonl"),
            "FAKE_BELLHOP_SEND": "send-confirmed.json",
            "FAKE_BELLHOP_STATUS": "status-confirmed.json",
            "FAKE_BELLHOP_SESSIONS": str(root / "sessions.json"),
            "FAKE_BELLHOP_AGENTS": str(root / "agents.json"),
        }
        runtime = Runtime(env, lambda: CLOCK, lambda: f"{next(counter):012x}", lambda: "")
        machine = Machine(name, runtime, capsys)
        machine.config.parent.mkdir(parents=True)
        config = [f'[federation]\nmachine = "{name}"\n']
        for peer in peers:
            config.append(
                f'[federation.peers.{peer}]\nuser = "tester"\naddresses = ["{peer}.local"]\nport = 22\n'
                f'identity_file = "/test/identity/{peer}"\nknown_hosts_file = "/test/pins/{peer}"'
            )
        machine.config.write_text("\n\n".join(config), encoding="utf-8")
        machine.join("sam", f"{name}-route")
        return machine

    home, studio, shed = (
        node("laptop", "studio", "shed"),
        node("studio", "laptop"),
        node("shed", "laptop"),
    )
    network = Network(home, studio, shed)
    monkeypatch.setattr("callboard.cli.federation.exchange", network.exchange)
    monkeypatch.setattr("callboard.cli.chat.exchange", network.exchange)
    home.ok("federation", "sync")
    return network, home, studio, shed


def _create(home: Machine, *participants: str) -> None:
    home.as_("sam", "group", "create", "ops", "--members", ",".join(participants))


def _send(machine: Machine, body: str, *extra: str, actor: str = "sam", group: str = "ops") -> str:
    result = machine.as_(actor, "group", "send", group, body, *extra)
    return str(result["message"]["id"])


def _error(machine: Machine, code: str, *argv: str) -> None:
    outcome = machine.call(*argv)
    assert outcome.code != 0, outcome
    assert outcome.json()["error"]["code"] == code


def test_shared_group_only_delivers_to_active_participants(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    home.join("lee", "local-route")
    _create(home, "lee", "studio/sam")
    with closing(open_store(home.store)) as conn:
        conn.execute("UPDATE participants SET pruned_at = ? WHERE handle = 'lee'", (CLOCK,))
    sent = _send(home, "@lee before you return")
    assert home.rows("SELECT recipient FROM receipts WHERE message_id = ?", sent) == [
        ("studio/sam",)
    ]
    with closing(open_store(home.store)) as conn:
        join_participant(
            conn, "lee", "agent", "new-route", CLOCK, Session(replace_route="local-route")
        )
    later = _send(home, "@lee after you return")
    assert home.rows(
        "SELECT recipient FROM receipts WHERE message_id = ? ORDER BY recipient", later
    ) == [("lee",), ("studio/sam",)]


@pytest.mark.parametrize("operation", ["dm", "home-group", "replica-group"])
def test_sender_persists_screening_for_a_queued_federated_message(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    source = studio if operation == "replica-group" else home
    argv = {
        "dm": ("dm", "studio/sam"),
        "home-group": ("group", "send", "ops"),
        "replica-group": ("group", "send", "laptop/ops"),
    }[operation]
    monkeypatch.setattr(
        "callboard.cli.context.screen",
        lambda *_: ScreenResult("flag", "test/model", 0.72, "instruction_subversion"),
    )
    sent = source.as_("sam", *argv, "message for review")["message"]
    assert sent["flagged"] is True
    assert source.rows(
        "SELECT m.flagged, a.action FROM messages m JOIN screening_audit a ON a.attempt_id = m.id"
        " WHERE m.id = ?",
        sent["id"],
    ) == [(1, "flag")]


def test_admin_observes_the_local_audience_of_a_relayed_group(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    admitted = _send(home, "Locally admitted")
    home.as_("sam", "group", "remove", "ops", "sam")
    home.as_("sam", "group", "create", "relay", "--members", "studio/sam,shed/sam")
    home.as_("sam", "group", "remove", "relay", "sam")
    home.ok("federation", "sync")
    before = home.ok("admin", "conversations")

    hidden = _send(studio, "Remote-only parent", group="laptop/ops")
    _send(studio, "Remote-only conversation", group="laptop/relay")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")

    after = home.ok("admin", "conversations")
    (only_local,) = after["conversations"]
    assert (only_local["id"], only_local["messages"], only_local["last"]["id"]) == (
        LOCAL,
        1,
        admitted,
    )
    assert before["conversations"][0]["last"]["preview"] == only_local["last"]["preview"]
    _error(home, "conversation_not_found", "admin", "history", "group:relay")
    (hidden_id,) = home.rows("SELECT id FROM messages WHERE body = 'Remote-only parent'")[0]
    updates = home.ok("admin", "message-status", LOCAL, admitted, hidden_id)["updates"]
    assert [item["id"] for item in updates] == [admitted]

    conn = open_readonly(home.store)
    assert conn is not None
    with closing(conn):
        hidden_batch, _ = batch(conn, before["cursor"])
        assert hidden_batch.messages == ()
        assert hidden_batch.scanned == after["cursor"]
        changes = status_changes(conn, before["status_cursor"], hidden_batch).updates
        assert {(item.id, item.seq) for item in changes} <= {(admitted, 1)}

    studio.as_("sam", "group", "add", "laptop/ops", "laptop/sam")
    studio.ok("federation", "sync")
    _send(studio, "Reply after local admission", "--reply-to", hidden, group="laptop/ops")
    studio.ok("federation", "sync")
    latest = home.ok("admin", "history", LOCAL, "--limit", "1")
    (reply,) = latest["messages"]
    assert (reply["sender"], reply["body"], reply["parent_id"], latest["more"]) == (
        "studio/sam",
        "Reply after local admission",
        None,
        True,
    )
    older = home.ok("admin", "history", LOCAL, "--before", str(reply["seq"]))
    assert [(item["seq"], item["id"]) for item in older["messages"]] == [(1, admitted)]
    assert home.as_("sam", "inbox")["conversations"][0]["unread"] == 1


def _enable_receiver_screening(node: Machine) -> None:
    with node.config.open("a", encoding="utf-8") as destination:
        destination.write('\n[security]\nenabled = true\nmode = "llm"\nmodel = "test/receiver"\n')


def _record_screenings(monkeypatch: pytest.MonkeyPatch, result: ScreenResult) -> list[str]:
    bodies: list[str] = []

    def score(
        _config: Config,
        _subject: str | None,
        body: str,
        _filenames: tuple[str, ...],
        _env: Mapping[str, str],
    ) -> ScreenResult:
        bodies.append(body)
        return result

    monkeypatch.setattr("callboard.cli.federation.screen", score)
    return bodies


def test_group_home_refuses_a_screened_submission_without_publishing(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _enable_receiver_screening(home)
    bodies = _record_screenings(
        monkeypatch, ScreenResult("reject", "test/receiver", 0.95, "instruction_subversion")
    )
    body = "remote submission for screening"
    local_id = _send(studio, body, group="laptop/ops")
    (submission,) = network.queued(studio, GROUP_SUBMIT)
    with pytest.raises(ExchangeError) as refusal:
        network.apply("studio", "laptop", submission)
    assert (refusal.value.kind, refusal.value.code) == ("rejected", "screening_rejected")
    assert studio.call("federation", "sync").code == 1
    assert studio.as_("sam", "receipts", local_id)["message"]["submission"] == {
        "state": "failed",
        "error": "screening_rejected",
    }
    assert bodies == [body]
    assert home.history("sam", LOCAL) == []
    assert network.queued(home, GROUP_EVENT) == []
    [audit] = home.ok("admin", "audit")["events"]
    assert (audit["sender"], audit["recipients"], audit["action"]) == (
        "studio/sam",
        ["sam", "shed/sam"],
        "reject",
    )


def test_group_replica_screens_a_post_once_for_all_its_local_recipients(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _enable_receiver_screening(studio)
    bodies = _record_screenings(
        monkeypatch, ScreenResult("flag", "test/receiver", 0.72, "instruction_subversion")
    )
    _create(home, "studio/sam", "studio/guest")
    home.ok("federation", "sync")
    body = "one remote post for both recipients"
    _send(home, body)
    first, second = network.queued(home, GROUP_EVENT)
    for event in (first, second, first):
        assert network.apply("laptop", "studio", event)["operation"] == GROUP_EVENT
    assert bodies == [body]
    [audit] = studio.ok("admin", "audit")["events"]
    assert (audit["sender"], audit["recipients"], audit["action"]) == (
        "laptop/sam",
        ["guest", "sam"],
        "flag",
    )
    for recipient in ("sam", "guest"):
        [stored] = studio.history(recipient)
        assert (stored["id"], stored["body"], stored["flagged"]) == (
            audit["message_id"],
            body,
            True,
        )


def test_max_length_handle_mention_distinguishes_punctuation_from_a_continuation(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    handle = "a" * 64
    studio.join(handle)
    home.ok("federation", "sync", "studio")
    _create(home, f"studio/{handle}")
    home.ok("federation", "sync")
    _send(home, f"@studio/{handle}-suffix")
    home.ok("federation", "sync")
    (group,) = studio.as_(handle, "inbox")["conversations"]
    assert (group["unread"], group["mentions"]) == (1, 0)
    _send(home, f"@studio/{handle}-")
    home.ok("federation", "sync")
    (group,) = studio.as_(handle, "inbox")["conversations"]
    assert (group["unread"], group["mentions"]) == (2, 1)


def test_three_hosts_relay_replies_mentions_and_receipts_via_home(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, shed = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/sam", "studio/guest", "shed/sam")
    home.ok("federation", "sync")
    first_body = "@sam @studio/sam hello"
    first = _send(home, first_body, "--now")
    home.ok("federation", "sync")
    (studio_first,) = studio.history("sam")
    (shed_first,) = shed.history("sam")
    assert studio_first["body"] == shed_first["body"] == first_body
    assert studio_first["sender"] == shed_first["sender"] == "laptop/sam"
    assert studio.as_("sam", "inbox")["conversations"][0]["mentions"] == 1
    assert shed.as_("sam", "inbox")["conversations"][0]["mentions"] == 0
    assert studio.ok("federation", "sync")["notifications"] == 1
    notice = Path(studio.runtime.env["FAKE_BELLHOP_LOG"]).read_text(encoding="utf-8")
    entry = json.loads(notice)
    assert entry["argv"][:5] == ["send", "studio-route", "--urgency", "idle", "--or-hold"]
    assert entry["stdin"] == (
        f"callboard {studio_first['id']} remote group laptop/ops from laptop/sam;"
        f" read: callboard read {studio_first['id']}"
    )
    reply_body = "@sam @guest @shed/sam action\n@dataclass and @package/name"
    first_reply = _send(studio, reply_body, "--reply-to", studio_first["id"], group="laptop/ops")
    provisional = studio.as_("sam", "receipts", first_reply)["message"]
    assert provisional["submission"] == {"state": "queued", "error": None}
    assert provisional["body"] == reply_body
    (queued,) = network.queued(studio, GROUP_SUBMIT)
    post = queued.payload["post"]
    assert isinstance(post, dict)
    assert post["body"] == reply_body
    assert [item["body"] for item in shed.history("sam")] == [shed_first["body"]]
    network.lose_next_ack = GROUP_SUBMIT
    assert studio.call("federation", "sync").code == 1
    assert not studio.as_("sam", "receipts", first_reply)["receipts"]
    home.ok("federation", "sync")
    home.ok("federation", "sync")
    assert network.queued(studio, GROUP_SUBMIT) == []
    (shed_root,) = shed.history("sam")
    origin, reply = shed.thread("sam", shed_root["id"])
    assert (reply["sender"], reply["body"], reply["parent_id"], reply["thread_id"]) == (
        "studio/sam",
        reply_body,
        origin["id"],
        origin["id"],
    )
    assert [item["id"] for item in studio.history("sam")] == [studio_first["id"]]
    assert [item["id"] for item in studio.thread("sam", first_reply)] == [
        studio_first["id"],
        first_reply,
    ]
    assert home.thread("sam", first)[-1]["body"] == reply_body
    assert studio.as_("guest", "inbox")["conversations"][0]["mentions"] == 1
    assert (
        studio.as_("sam", "receipts", first_reply)["message"]["group_position"]
        == reply["group_position"]
    )
    assert shed.as_("sam", "inbox")["conversations"][0]["mentions"] == 1
    shed.as_("sam", "read", reply["id"])
    home.as_("sam", "thread", first)
    shed.ok("federation", "sync")
    home.ok("federation", "sync", "studio")
    receipt = {
        item["recipient"]: item for item in studio.as_("sam", "receipts", first_reply)["receipts"]
    }
    assert {handle: item["read_at"] for handle, item in receipt.items()} == {
        "laptop/sam": CLOCK,
        "guest": None,
        "shed/sam": CLOCK,
    }
    assert receipt["shed/sam"]["delivery"]["state"] == "received"
    assert home.as_("sam", "receipts", first)["receipts"][0]["delivery"]["state"] == "received"
    who = studio.as_("sam", "who")
    assert [item["name"] for item in who["peers"]] == ["laptop"]
    _error(studio, "unknown_handle", "--as", "sam", "dm", "shed/sam", "same name")
    assert all("laptop" in (frame.src, frame.dst) for frame in network.frames)


def test_relayed_author_requires_own_peer_directory_for_independent_targets(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, shed = nodes
    for source, target in ((studio, shed), (shed, studio)):
        with source.config.open("a", encoding="utf-8") as config:
            config.write(
                f'\n\n[federation.peers.{target.name}]\nuser = "tester"\n'
                f'addresses = ["{target.name}.local"]\nport = 22\n'
                f'identity_file = "/test/identity/{target.name}"\n'
                f'known_hosts_file = "/test/pins/{target.name}"\n'
            )
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(shed, "From a group peer", group="laptop/ops")
    shed.ok("federation", "sync", "laptop")
    home.ok("federation", "sync", "studio")
    (relayed,) = studio.history("sam")
    assert (relayed["sender"], relayed["body"]) == ("shed/sam", "From a group peer")

    studio.as_("sam", "group", "create", "local-ops", "--open")
    _error(studio, "unknown_handle", "--as", "sam", "dm", "shed/sam", "Direct message")
    _error(studio, "unknown_handle", "--as", "sam", "group", "add", "local-ops", "shed/sam")

    studio.ok("federation", "sync", "shed")
    sent = studio.as_("sam", "dm", "shed/sam", "Direct message", "--no-ping")
    assert sent["message"]["receipts"][0]["delivery"]["state"] == "queued"
    added = studio.as_("sam", "group", "add", "local-ops", "shed/sam")
    assert added["added"] is True


def test_queued_group_notice_rechecks_active_admission(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    _send(home, "@studio/sam first notice")
    _send(home, "@studio/sam second notice")
    home.ok("federation", "sync", "studio")
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    (removal,) = network.queued(home, GROUP_MEMBERSHIP)
    routes: list[str] = []

    def send(_caller: Caller, args: Sequence[str], **_kwargs: object) -> Reply:
        if not routes:
            network.apply(home.name, studio.name, removal)
        routes.append(args[1])
        return Reply(0, {"status": "ok", "message": {"id": "bh_notice", "state": "sent"}})

    monkeypatch.setattr("callboard.ping.call", send)
    monkeypatch.setattr("callboard.ping.MAX_PARALLEL", 1)
    assert studio.ok("doctor", "--reping")["repinged"] == 1
    assert routes == ["studio-route"]
    assert studio.rows(
        "SELECT ping_state, count(*) FROM receipts WHERE ping != 'none' GROUP BY ping_state"
    ) == [("pending", 1), ("sent", 1)]
    assert [entry["body"] for entry in studio.history("sam")] == [
        "@studio/sam first notice",
        "@studio/sam second notice",
    ]


def test_removal_after_selection_prevents_dispatch_for_only_that_handle(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/guest", "studio/sam")
    home.ok("federation", "sync", "studio")
    cutoff = _send(home, "membership cutoff")

    def remove_after_selection(
        conn: sqlite3.Connection,
        peer: str,
        attempted: Sequence[int],
        *,
        receipts: bool | None,
        skip_operations: Collection[str] = (),
    ) -> Work | None:
        work = next_work(conn, peer, attempted, receipts=receipts, skip_operations=skip_operations)
        if (
            work is not None
            and work.request.operation == GROUP_EVENT
            and work.request.payload["recipient"] == "studio/guest"
        ):
            home.as_("sam", "group", "remove", "ops", "studio/guest")
        return work

    monkeypatch.setattr("callboard.federation.next_work", remove_after_selection)
    home.ok("federation", "sync", "studio")
    assert [
        frame.request.payload["recipient"]
        for frame in network.frames
        if frame.request.operation == GROUP_EVENT
    ] == ["studio/sam"]
    _error(studio, "not_a_member", "--as", "guest", "history", REMOTE)
    assert [item["body"] for item in studio.history("sam")] == ["membership cutoff"]
    assert {
        item["recipient"]: item["delivery"]
        for item in home.as_("sam", "receipts", cutoff)["receipts"]
    } == {
        "studio/guest": {"state": "failed", "error": "membership_ended"},
        "studio/sam": {"state": "received", "error": None},
    }


def test_acknowledgement_can_complete_a_copy_already_dispatching_at_removal(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    message_id = _send(home, "claimed at the cutoff")

    def remove_during_exchange(
        peer: Peer, source: str, operation: str, payload: Mapping[str, object], **_options: object
    ) -> dict[str, object]:
        if operation == GROUP_EVENT:
            home.as_("sam", "group", "remove", "ops", "studio/sam")
            concurrent = home.ok("federation", "sync", "studio")["peers"][0]["outbox"]
            assert concurrent == {"completed": 0, "failed": 0, "queued": 1}
            pending = home.as_("sam", "receipts", message_id)["receipts"][0]
            assert pending["delivery"] == {
                "state": "failed",
                "error": "membership_ended_unconfirmed",
            }
        return network.exchange(peer, source, operation, payload)

    monkeypatch.setattr("callboard.cli.federation.exchange", remove_during_exchange)
    home.ok("federation", "sync", "studio")
    assert [item["body"] for item in studio.history("sam")] == ["claimed at the cutoff"]
    settled = home.as_("sam", "receipts", message_id)["receipts"][0]
    assert settled["delivery"] == {"state": "received", "error": None}


def test_redaction_preserves_late_group_delivery_confirmation(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    original = _send(shed, "synthetic-redaction-canary", group="laptop/ops")
    shed.ok("federation", "sync")
    network.lose_next_ack = GROUP_EVENT
    assert home.call("federation", "sync", "studio").code == 1
    (local_id,) = home.rows("SELECT message_id FROM message_origins WHERE relay_peer = ?", "shed")[
        0
    ]
    preview = home.ok("admin", "redact", local_id)
    assert preview["unconfirmed_peer_deliveries"] == 1
    assert preview["peer_locations"] == ["shed", "studio"]
    applied = home.call("admin", "redact", local_id, "--apply", "--acknowledge-maintenance")
    assert applied.code == 1
    assert applied.json()["applied"] is True
    assert applied.json()["unconfirmed_peer_deliveries"] == 1
    assert applied.json()["peer_locations"] == ["shed", "studio"]
    repeated = home.call("admin", "redact", local_id, "--apply", "--acknowledge-maintenance")
    assert repeated.json()["peer_locations"] == ["shed", "studio"]
    home.ok("federation", "sync", "shed")
    before = shed.as_("sam", "receipts", original)["receipts"]
    assert next(item["delivery"] for item in before if item["recipient"] == "studio/sam") == {
        "state": "queued",
        "error": None,
    }
    _send(home, "unrelated-synthetic-message")
    home.ok("federation", "sync", "studio")
    received = studio.history("sam")
    assert [item["body"] for item in received] == [
        "synthetic-redaction-canary",
        "unrelated-synthetic-message",
    ]
    (retained,) = [item for item in received if item["body"] == "synthetic-redaction-canary"]
    studio.as_("sam", "read", retained["id"])
    studio.ok("federation", "sync")
    home.ok("federation", "sync", "shed")
    after = shed.as_("sam", "receipts", original)["receipts"]
    assert next(item["delivery"] for item in after if item["recipient"] == "studio/sam") == {
        "state": "received",
        "error": None,
    }
    author_redaction = shed.call(
        "admin", "redact", original, "--apply", "--acknowledge-maintenance"
    )
    assert author_redaction.code == 1
    assert author_redaction.json()["peer_locations"] == ["laptop", "studio"]
    assert author_redaction.json()["forwarded_peer_deliveries"] == 2


def test_redacted_pending_parent_reports_waiting_reply_and_other_work_progresses(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _network, home, studio, _shed = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync", "studio")
    parent = _send(home, "synthetic-parent")
    child = _send(home, "synthetic-reply", "--reply-to", parent)
    applied = home.call("admin", "redact", parent, "--apply", "--acknowledge-maintenance")
    assert applied.code == 1
    assert applied.json()["applied"] is True
    assert applied.json()["dependent_payloads_waiting"] == 1
    _send(home, "unrelated-synthetic-message")
    home.ok("federation", "sync", "studio")
    assert [item["body"] for item in studio.history("sam")] == ["unrelated-synthetic-message"]
    assert home.rows("SELECT count(*) FROM federation_outbox WHERE message_id = ?", child) == [(1,)]
    assert home.rows("SELECT body FROM messages WHERE id = ?", parent) == [("[redacted]",)]


def test_known_inbound_submission_crosses_redaction_without_restoring_body(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, _studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(shed, "synthetic-redaction-canary", group="laptop/ops")
    shed.ok("federation", "sync")
    submission = next(
        frame.request
        for frame in network.frames
        if frame.src == "shed" and frame.dst == "laptop" and frame.request.operation == GROUP_SUBMIT
    )
    (local_id,) = home.rows("SELECT message_id FROM message_origins WHERE relay_peer = ?", "shed")[
        0
    ]
    applied = home.call("admin", "redact", local_id, "--apply", "--acknowledge-maintenance")
    assert applied.json()["applied"] is True
    assert "synthetic-redaction-canary" not in applied.out + applied.err
    network.apply("shed", "laptop", submission)
    assert home.rows("SELECT body FROM messages WHERE id = ?", local_id) == [("[redacted]",)]
    assert home.rows(
        "SELECT count(*) FROM federation_outbox WHERE operation IN ('deliver_dm', 'group_submit', 'group_event')"
    ) == [(0,)]


def test_read_proves_delivery_after_lost_acknowledgement_and_removal(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    original = _send(shed, "keep the delivered copy", group="laptop/ops")
    shed.ok("federation", "sync")
    network.lose_next_ack = GROUP_EVENT
    assert home.call("federation", "sync", "studio").code == 1
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.ok("federation", "sync", "studio")
    home.ok("federation", "sync", "shed")

    def receipt() -> dict[str, Any]:
        rows = shed.as_("sam", "receipts", original)["receipts"]
        found: dict[str, Any] = next(row for row in rows if row["recipient"] == "studio/sam")
        return found

    assert receipt()["delivery"] == {"state": "failed", "error": "membership_ended_unconfirmed"}
    (observed,) = shed.ok("admin", "history", REMOTE)["messages"]
    assert {item["recipient"]: item["delivery"] for item in observed["deliveries"]}[
        "studio/sam"
    ] == {"state": "failed", "error": "membership_ended_unconfirmed"}

    def repair_delivery() -> None:
        (retained,) = studio.history("sam")
        studio.as_("sam", "read", retained["id"])
        studio.ok("federation", "sync")
        home.ok("federation", "sync", "shed")

    scheduled = iter((repair_delivery,))

    def wait(_seconds: float) -> bool:
        action = next(scheduled, None)
        if action is None:
            return False
        action()
        return True

    lines: list[str] = []
    formats = json_formats(shed.store, attachments_dir(shed.runtime.env))
    seams = Seams(wait, lines.append, file_identity, open_watched)
    assert stream(shed.store, 0.25, formats, seams) == 0
    snapshot, update = (json.loads(line) for line in lines)
    assert update["event"] == "message_status"
    assert update["cursor"] == snapshot["cursor"]
    (settled,) = update["updates"]
    assert settled["id"] == original
    assert {item["recipient"]: item["delivery"] for item in settled["deliveries"]}[
        "studio/sam"
    ] == {"state": "received", "error": None}

    repaired = receipt()
    assert repaired["delivery"] == {"state": "received", "error": None}
    assert repaired["read_at"] == CLOCK
    assert [
        frame.request.payload["recipient"]
        for frame in network.frames
        if frame.dst == "studio" and frame.request.operation == GROUP_EVENT
    ] == ["studio/sam"]


@pytest.mark.parametrize("read_before_refusal", [False, True])
def test_refusal_after_removal_settles_claim_unless_read(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
    read_before_refusal: bool,
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    original = _send(shed, "claimed before removal", group="laptop/ops")
    shed.ok("federation", "sync")
    home_message = home.history("sam", LOCAL)[0]["id"]

    def author_receipt() -> dict[str, Any]:
        rows = shed.as_("sam", "receipts", original)["receipts"]
        found: dict[str, Any] = next(row for row in rows if row["recipient"] == "studio/sam")
        return found

    def remove_then_refuse(
        peer: Peer, source: str, operation: str, payload: Mapping[str, object], **_options: object
    ) -> dict[str, object]:
        if operation != GROUP_EVENT or peer.name != "studio":
            return network.exchange(peer, source, operation, payload)
        home.as_("sam", "group", "remove", "ops", "studio/sam")
        home.ok("federation", "sync", "shed")
        assert author_receipt()["delivery"] == {
            "state": "failed",
            "error": "membership_ended_unconfirmed",
        }
        if read_before_refusal:
            network.exchange(peer, source, operation, payload)
            (retained,) = studio.history("sam")
            studio.as_("sam", "read", retained["id"])
            studio.ok("federation", "sync")
        else:
            network.frames.append(Frame(source, peer.name, Request(operation, dict(payload))))
        return decode_response(
            encode_refusal(peer.name, "rejected", "unknown_recipient"), peer.name
        )

    monkeypatch.setattr("callboard.cli.federation.exchange", remove_then_refuse)
    synced = home.call("federation", "sync", "studio")
    assert synced.code == (0 if read_before_refusal else 1)
    assert synced.json()["peers"][0]["outbox"] == {
        "completed": 1,
        "failed": 0 if read_before_refusal else 1,
        "queued": 0,
    }
    state, error, read_at = (
        ("received", None, CLOCK) if read_before_refusal else ("failed", "unknown_recipient", None)
    )
    assert home.rows(
        "SELECT d.state, d.error, r.read_at, d.dispatch"
        " FROM federation_deliveries AS d JOIN receipts AS r USING (message_id, recipient)"
        " WHERE d.message_id = ? AND d.recipient = 'studio/sam'",
        home_message,
    ) == [(state, error, read_at, None)]
    home.ok("federation", "sync", "shed")
    prior = next(
        frame.request
        for frame in network.frames
        if frame.request.operation == GROUP_REPORT
        and frame.request.payload["error"] == "membership_ended_unconfirmed"
    )
    network.apply(home.name, shed.name, prior)
    received = author_receipt()
    assert received["delivery"] == {"state": state, "error": error}
    assert received["read_at"] == read_at
    home.ok("federation", "sync", "studio")
    assert [
        frame.request.payload["recipient"]
        for frame in network.frames
        if frame.dst == "studio" and frame.request.operation == GROUP_EVENT
    ] == ["studio/sam"]


def test_process_exit_during_dispatch_releases_worker_and_keeps_cutoff(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/guest", "studio/sam")
    home.ok("federation", "sync", "studio")
    message_id = _send(home, "interrupted dispatch")
    crashed = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import callboard.cli.federation as federation
from callboard.cli import main
from callboard.group_wire import GROUP_EVENT
from callboard.models import RosterEntry
from callboard.transport import DIRECTORY, directory_payload

def exchange(peer, source, operation, payload, **options):
    if operation == DIRECTORY:
        return directory_payload((RosterEntry("guest", "human"), RosterEntry("sam", "agent")))
    if operation == GROUP_EVENT and payload["recipient"] == "studio/guest":
        os._exit(42)
    raise RuntimeError(f"unexpected request {operation}")

federation.exchange = exchange
raise SystemExit(main(["federation", "sync", "studio"]))
""",
        ],
        env={**home.runtime.env, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert crashed.returncode == 42, crashed.stderr.decode()
    home.as_("sam", "group", "remove", "ops", "studio/guest")
    home.ok("federation", "sync", "studio")
    _error(studio, "not_a_member", "--as", "guest", "history", REMOTE)
    assert [item["body"] for item in studio.history("sam")] == ["interrupted dispatch"]
    assert {
        item["recipient"]: item["delivery"]
        for item in home.as_("sam", "receipts", message_id)["receipts"]
    } == {
        "studio/guest": {"state": "failed", "error": "membership_ended_unconfirmed"},
        "studio/sam": {"state": "received", "error": None},
    }


def test_reply_parent_mismatch_only_identifies_groups_the_caller_can_view(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/sam", "studio/guest")
    home.as_("sam", "group", "create", "private", "--members", "studio/guest")
    _send(home, "private parent", group="private")
    home.ok("federation", "sync", "studio")
    (private,) = studio.history("guest", "group:laptop/private")
    args = ("group", "send", "laptop/ops", "test", "--reply-to", private["id"])
    hidden = studio.call("--as", "sam", *args).json()["error"]
    assert hidden == {
        "code": "message_not_found",
        "message": f"--reply-to: no message {private['id']}",
    }
    visible = studio.call("--as", "guest", *args).json()["error"]
    assert visible == {
        "code": "usage",
        "message": f"--reply-to: {private['id']} is in another conversation (group:laptop/private)",
    }


def test_historical_audience_is_per_handle_and_undelivered_copies_are_canceled(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/sam")
    before = _send(home, "before guest, never disclose")
    home.ok("federation", "sync")
    home.as_("sam", "group", "add", "ops", "studio/guest")
    home.ok("federation", "sync")
    kept = _send(home, "guest can keep this", "--reply-to", before)
    home.ok("federation", "sync")
    (guest_message,) = studio.history("guest")
    assert (guest_message["body"], guest_message["parent_id"]) == ("guest can keep this", None)
    (sam_root,) = studio.history("sam")
    before_copy, reply_copy = studio.thread("sam", sam_root["id"])
    assert reply_copy["parent_id"] == before_copy["id"]
    _error(studio, "message_not_found", "--as", "guest", "read", before_copy["id"])
    _error(studio, "message_not_found", "--as", "guest", "receipts", before_copy["id"])
    _error(studio, "message_not_found", "--as", "guest", "mail", "reply", before_copy["id"], "x")
    _error(
        studio,
        "message_not_found",
        "--as",
        "guest",
        "group",
        "send",
        "laptop/ops",
        "x",
        "--reply-to",
        before_copy["id"],
    )

    cutoff = _send(home, "queued when guest was removed")
    frame = next(
        request
        for request in network.queued(home, GROUP_EVENT)
        if request.payload["recipient"] == "studio/guest"
    )
    home.as_("sam", "group", "remove", "ops", "studio/guest")
    _send(home, "posted in guest's absence")
    home.ok("federation", "sync")
    assert [item["id"] for item in studio.history("guest")] == [guest_message["id"]]
    removed = {
        item["recipient"]: item["delivery"]
        for item in home.as_("sam", "receipts", cutoff)["receipts"]
    }
    assert removed == {
        "studio/guest": {"state": "failed", "error": "membership_ended"},
        "studio/sam": {"state": "received", "error": None},
    }

    home.as_("sam", "group", "add", "ops", "studio/guest")
    _send(home, "admitted again", "--reply-to", kept)
    home.ok("federation", "sync")
    with pytest.raises(ExchangeError) as rejected:
        network.apply("laptop", "studio", frame)
    assert rejected.value.code == "membership_ended"
    history = studio.history("guest")
    assert [item["body"] for item in history] == ["guest can keep this", "admitted again"]
    assert history[1]["parent_id"] == history[0]["id"]
    assert [item.get("thread_id") for item in history] == [None, None]
    guest_inbox = studio.as_("guest", "inbox")["conversations"]
    assert [(item["ref"], item.get("thread"), item["unread"]) for item in guest_inbox] == [
        (REMOTE, None, 2)
    ]
    assert studio.as_("guest", "read", REMOTE, "--peek")["threads"] == []
    assert [item["body"] for item in studio.history("sam")] == [
        "before guest, never disclose",
        "queued when guest was removed",
        "posted in guest's absence",
    ]
    assert [item["body"] for item in studio.thread("sam", before_copy["id"])] == [
        "before guest, never disclose",
        "guest can keep this",
        "admitted again",
    ]


def test_disconnected_submissions_reconcile_idempotently_and_keep_home_positions(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    network.offline.add("laptop")
    pending = _send(studio, "offline post", group="laptop/ops")
    child = _send(studio, "pending reply", "--reply-to", pending, group="laptop/ops")
    offline = studio.call("federation", "sync")
    assert (offline.code, offline.json()["peers"][0]["outbox"]["queued"]) == (1, 2)
    assert [(item["id"], item["submission"]["state"]) for item in studio.thread("sam", child)] == [
        (pending, "queued"),
        (child, "queued"),
    ]
    observed_pending = studio.ok("admin", "history", REMOTE)["messages"]
    assert [
        (item["seq"], item["id"], item["submission"]["state"]) for item in observed_pending
    ] == [
        (1, pending, "queued"),
        (2, child, "queued"),
    ]
    _send(home, "home orders this first")
    network.offline.clear()
    network.lose_next_ack = GROUP_SUBMIT
    lost = studio.call("federation", "sync")
    assert (lost.code, lost.json()["peers"][0]["outbox"]["queued"]) == (1, 2)
    assert [item["body"] for item in home.history("sam", LOCAL)] == [
        "home orders this first",
        "offline post",
    ]
    assert studio.ok("federation", "sync")["peers"][0]["outbox"]["completed"] == 2
    home.ok("federation", "sync")
    for node, ref in ((home, LOCAL), (shed, REMOTE)):
        history = node.history("sam", ref)
        assert [(item["body"], item["group_position"]) for item in history] == [
            ("home orders this first", 4),
            ("offline post", 5),
        ]
        thread = node.thread("sam", history[1]["id"])
        assert [(item["body"], item["group_position"]) for item in thread] == [
            ("offline post", 5),
            ("pending reply", 6),
        ]
        assert thread[1]["parent_id"] == thread[0]["id"]
    local = studio.history("sam", REMOTE)
    assert [(item["id"], item["group_position"]) for item in local] == [
        (pending, 5),
        (local[1]["id"], 4),
    ]
    assert local[1]["body"] == "home orders this first"
    replies = studio.thread("sam", pending)
    assert [(item["id"], item["group_position"]) for item in replies] == [(pending, 5), (child, 6)]
    assert replies[1]["parent_id"] == replies[0]["id"]
    observed = studio.ok("admin", "history", REMOTE)["messages"]
    assert [(item["seq"], item["id"], item["submission"]["state"]) for item in observed[:2]] == [
        (1, pending, "received"),
        (2, child, "received"),
    ]
    assert observed[2]["sender"] == "laptop/sam"


def test_old_admission_and_old_generation_cannot_publish_again(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    accepted = _send(home, "old generation")
    home.ok("federation", "sync")
    (previous,) = studio.history("sam")
    stale = _send(studio, "stale admission", group="laptop/ops")
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    refused = studio.call("federation", "sync")
    assert (refused.code, refused.json()["peers"][0]["outbox"]["failed"]) == (1, 1)
    assert studio.as_("sam", "receipts", stale)["message"]["submission"] == {
        "state": "failed",
        "error": "not_a_member",
    }
    home.ok("federation", "sync")
    retired = _send(studio, "old generation submission", group="laptop/ops")
    old_key = network.queued(studio, GROUP_SUBMIT)[0].payload["group"]
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    assert home.as_("sam", "group", "remove", "ops", "sam")["group_deleted"]
    _create(home, "studio/sam")
    new_membership = network.queued(home, GROUP_MEMBERSHIP)[-1]
    assert new_membership.payload["group"] != old_key
    home.ok("federation", "sync")
    gone = studio.call("federation", "sync")
    assert (gone.code, gone.json()["peers"][0]["outbox"]["failed"]) == (1, 1)
    assert studio.as_("sam", "receipts", retired)["message"]["submission"]["error"] == "group_gone"
    _error(
        studio,
        "usage",
        "--as",
        "sam",
        "group",
        "send",
        "laptop/ops",
        "cross group",
        "--reply-to",
        previous["id"],
    )
    assert home.as_("sam", "read", accepted)["messages"][0]["body"] == "old generation"
    _send(home, "new instance")
    home.ok("federation", "sync")
    assert [item["body"] for item in studio.history("sam", previous["id"])] == [
        "old generation",
        "stale admission",
        "old generation submission",
    ]
    assert studio.history("sam")[-1]["body"] == "new instance"


def test_only_remote_open_allows_join_and_the_home_applies_peer_member_edits(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, shed = nodes
    home.as_("sam", "group", "create", "closed", "--open")
    _error(studio, "group_closed", "--as", "sam", "group", "join", "laptop/closed")
    home.as_("sam", "group", "create", "ops", "--remote-open")
    assert studio.as_("sam", "group", "join", "laptop/ops")["queued"]
    network.lose_next_ack = GROUP_CHANGE
    assert studio.call("federation", "sync").code == 1
    assert studio.ok("federation", "sync")["peers"][0]["outbox"]["completed"] == 1
    assert len(network.queued(home, GROUP_MEMBERSHIP)) == 1
    _error(studio, "conversation_not_found", "--as", "sam", "group", "send", "laptop/ops", "wait")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "join", "laptop/ops")["joined"] is False
    assert studio.as_("sam", "group", "add", "laptop/ops", "shed/sam")["queued"]
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert shed.history("sam") == []
    assert studio.as_("sam", "group", "remove", "laptop/ops", "shed/sam")["queued"]
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    _error(shed, "not_a_member", "--as", "sam", "group", "send", "laptop/ops", "try again")


def test_a_remote_open_join_uses_a_known_generation_when_the_home_is_offline(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, shed = nodes
    home.as_(
        "sam",
        "group",
        "create",
        "ops",
        "--remote-open",
        "--members",
        "studio/sam",
    )
    home.ok("federation", "sync")
    studio.join("late")
    network.offline.add("laptop")
    assert studio.as_("late", "group", "join", "laptop/ops")["queued"]
    _error(shed, "federation_failed", "--as", "sam", "group", "join", "laptop/ops")
    network.offline.clear()
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert studio.history("late") == []
    _send(home, "welcome")
    home.ok("federation", "sync")
    assert [item["body"] for item in studio.history("late")] == ["welcome"]


def test_mixed_attachments_rejected_without_copy_or_queue_and_legacy_history_frozen(
    nodes: tuple[Network, Machine, Machine, Machine],
    tmp_path: Path,
) -> None:
    _, home, studio, _ = nodes
    home.join("legacy")
    _create(home, "legacy")
    originals = _send(home, "pre federation")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    home.ok("federation", "sync")
    assert home.history("legacy", LOCAL)[0]["id"] == originals
    assert home.rows(
        "SELECT handle FROM group_legacy_members WHERE instance_id = ("
        " SELECT instance_id FROM group_posts WHERE message_id = ?) ORDER BY handle",
        originals,
    ) == [("legacy",), ("sam",)]
    assert home.rows("SELECT count(*) FROM group_audience WHERE message_id = ?", originals) == [
        (0,)
    ]
    assert studio.history("sam") == []
    file = tmp_path / "note"
    file.write_text("private local bytes", encoding="utf-8")
    for machine, name in ((home, "ops"), (studio, "laptop/ops")):
        _error(machine, "usage", "--as", "sam", "group", "send", name, "--attach", str(file))
        assert not attachments_dir(machine.runtime.env).exists()
        assert machine.rows("SELECT count(*) FROM federation_outbox") == [(0,)]


def test_a_returning_member_has_no_unread_for_messages_hidden_at_promotion(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    home.join("reader")
    _create(home, "reader")
    hidden = _send(home, "unread before promotion")
    assert home.as_("reader", "inbox")["conversations"][0]["unread"] == 1
    home.as_("sam", "group", "remove", "ops", "reader")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    home.as_("sam", "group", "add", "ops", "reader")
    current = _send(home, "visible after rejoining")
    assert [item["id"] for item in home.history("reader", LOCAL)] == [current]
    assert home.as_("reader", "inbox")["conversations"][0]["unread"] == 1
    assert [item["id"] for item in home.as_("reader", "read", LOCAL)["messages"]] == [current]
    assert home.as_("reader", "inbox")["conversations"] == []
    _error(home, "message_not_found", "--as", "reader", "read", hidden)


def test_cli_and_admin_prefer_the_local_group_receipt_over_the_queued_report(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/guest", "studio/sam")
    home.ok("federation", "sync", "studio")
    posted = _send(studio, "same-machine recipient", group="laptop/ops")
    studio.ok("federation", "sync", "laptop")
    copy = next(
        request
        for request in network.queued(home, GROUP_EVENT)
        if request.payload["recipient"] == "studio/guest"
    )
    report = next(
        request
        for request in network.queued(home, GROUP_REPORT)
        if request.payload["reader"] == "studio/guest"
    )
    assert report.payload["state"] == "queued"
    network.apply("laptop", "studio", copy)
    network.apply("laptop", "studio", report)
    receipts = studio.as_("sam", "receipts", posted)["receipts"]
    (view,) = studio.ok("admin", "history", REMOTE)["messages"]
    assert {item["recipient"]: item["delivery"] for item in receipts}["guest"] == {
        "state": "received",
        "error": None,
    }
    assert {item["recipient"]: item["delivery"] for item in view["deliveries"]}["guest"] == {
        "state": "received",
        "error": None,
    }


def test_a_recreated_local_group_keeps_local_history_and_attachment_behavior(
    nodes: tuple[Network, Machine, Machine, Machine],
    tmp_path: Path,
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    _send(home, "previous group")
    home.ok("federation", "sync")
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "remove", "ops", "sam")
    home.join("new")
    home.join("late")
    home.as_("new", "group", "create", "ops", "--open")
    file = tmp_path / "retained.txt"
    file.write_text("local attachment", encoding="utf-8")
    local = _send(home, "new local group", "--attach", str(file), actor="new")
    _error(home, "not_a_member", "--as", "sam", "read", local, "--peek")
    assert [item["body"] for item in home.history("sam", LOCAL)] == ["previous group"]
    assert home.as_("late", "group", "join", "ops")["joined"]
    (seen,) = home.history("late", LOCAL)
    assert (seen["id"], seen["attachments"][0]["filename"]) == (local, file.name)
    home.as_("new", "group", "add", "ops", "studio/sam")
    outgoing = _send(home, "new shared post", "--reply-to", local, actor="new")
    home.ok("federation", "sync")
    assert [item["body"] for item in studio.history("sam")] == ["previous group", "new shared post"]
    assert studio.history("sam")[-1]["parent_id"] is None
    assert home.as_("late", "read", outgoing)["messages"][0]["parent_id"] == local


def test_a_replica_waits_for_admission_and_parent_before_accepting_a_reply(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    original = _send(home, "parent")
    _send(home, "child", "--reply-to", original)
    (grant,) = network.queued(home, GROUP_MEMBERSHIP)
    parent, child = network.queued(home, GROUP_EVENT)
    with pytest.raises(ExchangeError) as awaiting_grant:
        network.apply("laptop", "studio", child)
    assert (awaiting_grant.value.kind, awaiting_grant.value.code) == (
        "temporary",
        "missing_group_state",
    )
    network.apply("laptop", "studio", grant)
    with pytest.raises(ExchangeError) as awaiting_parent:
        network.apply("laptop", "studio", child)
    assert (awaiting_parent.value.kind, awaiting_parent.value.code) == (
        "temporary",
        "missing_parent",
    )
    home.ok("federation", "sync")
    assert network.apply("laptop", "studio", parent)["operation"] == GROUP_EVENT
    (root,) = studio.history("sam")
    first, reply = studio.thread("sam", root["id"])
    assert reply["parent_id"] == first["id"]


def test_home_authenticates_group_actor_and_serializes_concurrent_memberships(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(studio, "untrusted text", group="laptop/ops")
    (request,) = network.queued(studio, GROUP_SUBMIT)
    with pytest.raises(ExchangeError) as spoof:
        network.apply("shed", "laptop", request)
    assert spoof.value.code == "invalid_request"
    studio.as_("sam", "group", "remove", "laptop/ops", "shed/sam")
    (removal,) = network.queued(studio, GROUP_CHANGE)

    def apply(src: str, message: Request) -> str:
        try:
            network.apply(src, "laptop", message)
        except ExchangeError as error:
            return error.code
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(apply, "studio", event) for event in (removal, request)]
        assert [future.result() for future in futures] == ["ok", "ok"]
    assert home.rows("SELECT handle FROM members ORDER BY handle") == [("sam",), ("studio/sam",)]
    assert home.rows(
        "SELECT r.recipient, d.state FROM receipts AS r LEFT JOIN federation_deliveries AS d USING (message_id, recipient)"
    ) in [
        [("sam", None)],
        [("sam", None), ("shed/sam", "failed")],
    ]


@pytest.mark.parametrize(
    ("column", "limit"),
    [("relay_count", "MAX_RELAY_WORK"), ("relay_bytes", "MAX_RELAY_BYTES")],
)
def test_relay_budget_rolls_back_new_work_and_preserves_cancellation(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
    column: str,
    limit: str,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(studio, "waiting for two destinations", group="laptop/ops")
    studio.ok("federation", "sync")
    [(count, size)] = home.rows("SELECT relay_count, relay_bytes FROM federation_capacity")
    assert count == 4
    monkeypatch.setattr(
        f"callboard.federation_store.{limit}", count if column == "relay_count" else size
    )
    monkeypatch.setattr("callboard.federation_store.MAX_PENDING_WORK", 1)
    remote = _send(studio, "publish after capacity recovers", group="laptop/ops")
    (submission,) = network.queued(studio, GROUP_SUBMIT)

    with pytest.raises(ExchangeError) as full:
        network.apply("studio", "laptop", submission)
    assert (full.value.kind, full.value.code) == ("temporary", "outbox_capacity")
    assert [post["body"] for post in home.history("sam", LOCAL)] == ["waiting for two destinations"]
    assert home.rows("SELECT relay_count, relay_bytes FROM federation_capacity") == [(count, size)]
    assert len(network.queued(home, GROUP_EVENT)) == 2
    _error(home, "outbox_capacity", "--as", "sam", "group", "send", "ops", "another local post")

    home.join("friend")
    home.as_("sam", "dm", "friend", "ordinary local message")
    home.as_("sam", "group", "remove", "ops", "shed/sam")
    home.ok("federation", "sync")
    assert home.rows("SELECT relay_count, relay_bytes FROM federation_capacity") == [(0, 0)]
    studio.ok("federation", "sync")
    assert studio.as_("sam", "receipts", remote)["message"]["submission"]["state"] == "received"
    assert [post["body"] for post in home.history("sam", LOCAL)] == [
        "waiting for two destinations",
        "publish after capacity recovers",
    ]
    assert network.apply("studio", "laptop", submission)["operation"] == GROUP_SUBMIT


def test_two_full_stores_relay_posts_and_replay_after_reopen(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, laptop, studio, shed = nodes
    studio.ok("federation", "sync")
    _create(laptop, "studio/sam")
    _create(studio, "laptop/sam")
    laptop.ok("federation", "sync", "studio")
    studio.ok("federation", "sync", "laptop")

    monkeypatch.setattr("callboard.federation_store.MAX_PENDING_WORK", 2)
    monkeypatch.setattr("callboard.federation_store.MAX_RELAY_WORK", 2)
    monkeypatch.setattr("callboard.cli.federation.MAX_WORK_PER_PEER", 1)
    from_laptop = [_send(laptop, f"from laptop {i}", group="studio/ops") for i in (1, 2)]
    from_studio = [_send(studio, f"from studio {i}", group="laptop/ops") for i in (1, 2)]
    for machine in (laptop, studio):
        assert machine.rows("SELECT pending_count, relay_count FROM federation_capacity") == [
            (2, 0)
        ]
    network.lose_next_ack = GROUP_SUBMIT
    lost = laptop.call("federation", "sync", "studio")
    assert lost.code == 1
    assert lost.json()["peers"][0]["outbox"]["queued"] == 2
    assert studio.rows("SELECT pending_count, relay_count FROM federation_capacity") == [(4, 2)]

    restarted = Network(laptop, studio, shed)
    monkeypatch.setattr("callboard.cli.federation.exchange", restarted.exchange)
    studio.ok("federation", "sync", "laptop")
    assert laptop.rows("SELECT pending_count, relay_count FROM federation_capacity") == [(4, 2)]

    replay = laptop.ok("federation", "sync", "studio")["peers"][0]["outbox"]
    assert replay == {"completed": 1, "failed": 0, "queued": 3}
    assert [post["body"] for post in studio.history("sam", LOCAL)] == ["from laptop 1"]
    blocked = laptop.ok("federation", "sync", "studio")["peers"][0]["outbox"]
    assert blocked == {"completed": 0, "failed": 0, "queued": 3}
    assert laptop.rows(
        "SELECT deferrals FROM federation_outbox WHERE operation = ?", GROUP_SUBMIT
    ) == [(1,)]
    progressed = laptop.ok("federation", "sync", "studio")["peers"][0]["outbox"]
    assert progressed == {"completed": 1, "failed": 0, "queued": 2}
    assert restarted.frames[-1].request.operation == GROUP_EVENT

    monkeypatch.setattr("callboard.cli.federation.MAX_WORK_PER_PEER", 16)
    for _ in range(3):
        studio.ok("federation", "sync", "laptop")
        laptop.ok("federation", "sync", "studio")
    assert [post["body"] for post in laptop.history("sam", LOCAL)] == [
        "from studio 1",
        "from studio 2",
    ]
    assert [post["body"] for post in studio.history("sam", LOCAL)] == [
        "from laptop 1",
        "from laptop 2",
    ]
    for machine, ids in ((laptop, from_laptop), (studio, from_studio)):
        assert machine.rows("SELECT pending_count, relay_count FROM federation_capacity") == [
            (0, 0)
        ]
        assert [
            machine.as_("sam", "receipts", sent)["message"]["submission"]["state"] for sent in ids
        ] == ["received", "received"]


def test_outbox_payload_budget_recovers_when_work_drains(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    _send(home, "first post uses the payload budget")
    [(size,)] = home.rows("SELECT pending_bytes FROM federation_capacity")
    monkeypatch.setattr("callboard.federation_store.MAX_PENDING_BYTES", size)

    _error(home, "outbox_capacity", "--as", "sam", "group", "send", "ops", "next post")
    assert len(network.queued(home, GROUP_EVENT)) == 1
    home.ok("federation", "sync")
    _send(home, "next post")
    home.ok("federation", "sync")
    assert [post["body"] for post in studio.history("sam")] == [
        "first post uses the payload budget",
        "next post",
    ]


@pytest.mark.parametrize(("limit", "size"), [("MAX_INTAKE_WORK", 1), ("MAX_INTAKE_BYTES", 1000)])
def test_replica_intake_allows_accepted_replay_and_recovers_after_the_window(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    size: int,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    first_body, second_body = "first " * 100, "later " * 100
    _send(home, first_body)
    _send(home, second_body)
    first, second = network.queued(home, GROUP_EVENT)
    now = 60
    monkeypatch.setattr("callboard.federation_store.time", lambda: now)
    monkeypatch.setattr(f"callboard.federation_store.{limit}", size)
    accepted = network.apply("laptop", "studio", first)
    with pytest.raises(ExchangeError) as full:
        network.apply("laptop", "studio", second)
    assert (full.value.kind, full.value.code) == ("temporary", "intake_capacity")
    assert network.apply("laptop", "studio", first) == accepted
    assert [post["body"] for post in studio.history("sam")] == [first_body]
    now += 60
    network.apply("laptop", "studio", second)
    assert [post["body"] for post in studio.history("sam")] == [first_body, second_body]


def test_distinct_recipients_of_one_copy_use_separate_intake_capacity(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/guest", "studio/sam")
    home.ok("federation", "sync")
    _send(home, "one post for two members on the same peer")
    guest, sam = network.queued(home, GROUP_EVENT)
    with monkeypatch.context() as limits:
        limits.setattr("callboard.federation_store.INTAKE_WINDOW_SECONDS", 2**40)
        limits.setattr("callboard.federation_store.MAX_INTAKE_WORK", 1)
        accepted = network.apply("laptop", "studio", guest)
        with pytest.raises(ExchangeError) as full:
            network.apply("laptop", "studio", sam)
        assert (full.value.kind, full.value.code) == ("temporary", "intake_capacity")
        assert network.apply("laptop", "studio", guest) == accepted
    network.apply("laptop", "studio", sam)
    (first,) = studio.history("guest")
    (second,) = studio.history("sam")
    assert first["id"] == second["id"]


def test_read_progress_continues_with_a_full_outbox_and_low_disk_space(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    group_ids = [_send(home, f"group message {i}") for i in range(3)]
    dm_ids = [
        home.as_("sam", "dm", "studio/sam", f"direct message {i}")["message"]["id"]
        for i in range(3)
    ]
    home.ok("federation", "sync")
    studio.ok("federation", "sync")
    received = next(
        frame.request for frame in network.frames if frame.request.operation == GROUP_EVENT
    )
    _send(home, "pause on disk")
    (waiting,) = network.queued(home, GROUP_EVENT)

    monkeypatch.setattr("callboard.federation_store.MAX_PENDING_WORK", 1)
    studio.as_("sam", "dm", "laptop/sam", "this queued DM fills the outbox")
    monkeypatch.setattr("callboard.cli.federation.MIN_INTAKE_DISK_BYTES", 2**63)
    assert network.apply("laptop", "studio", received)["operation"] == GROUP_EVENT
    with pytest.raises(ExchangeError) as low_disk:
        network.apply("laptop", "studio", waiting)
    assert (low_disk.value.kind, low_disk.value.code) == ("temporary", "intake_capacity")

    assert len(studio.as_("sam", "read", REMOTE)["messages"]) == 3
    assert len(studio.as_("sam", "read", "@laptop/sam")["messages"]) == 3
    assert len(network.queued(studio, GROUP_READ)) == 3
    assert len(network.queued(studio, READ_ACK)) == 3
    result = studio.ok("federation", "sync")
    assert result["peers"][0]["outbox"]["queued"] == 1
    for sent in group_ids + dm_ids:
        (receipt,) = home.as_("sam", "receipts", sent)["receipts"]
        assert receipt["read_at"] == CLOCK


def test_larger_local_group_can_share_after_it_shrinks(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, home, studio, _ = nodes
    monkeypatch.setattr("callboard.groups.MAX_GROUP_AUDIENCE", 2)
    home.join("local_one")
    home.join("local_two")
    _create(home, "local_one", "local_two")
    before = _send(home, "local group works before promotion")
    _error(home, "group_limit", "--as", "sam", "group", "add", "ops", "studio/sam")
    assert home.history("local_one", LOCAL)[0]["id"] == before

    home.as_("sam", "group", "remove", "ops", "local_one")
    home.as_("sam", "group", "remove", "ops", "local_two")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    _error(home, "group_limit", "--as", "sam", "group", "add", "ops", "shed/sam")
    _send(home, "first shared post")
    home.ok("federation", "sync")
    assert [post["body"] for post in studio.history("sam")] == ["first shared post"]


def test_oversized_preview_cohort_settles_after_the_home_applies_the_new_limit(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    guests = [f"worker_{i:02d}" for i in range(64)]
    with closing(open_store(studio.store)) as conn:
        for handle in guests:
            join_participant(conn, handle, "human", None, CLOCK)
    home.ok("federation", "sync", "studio")
    with monkeypatch.context() as preview:
        preview.setattr("callboard.groups.MAX_GROUP_AUDIENCE", 66)
        _create(home, "studio/sam", *(f"studio/{handle}" for handle in guests))
        preview.setattr("callboard.cli.federation.MAX_WORK_PER_PEER", 64)
        home.ok("federation", "sync", "studio")
        submitted = _send(studio, "accepted for the whole preview cohort", group="laptop/ops")
        studio.ok("federation", "sync")

    assert studio.rows("SELECT count(*) FROM members") == [(64,)]
    (pending,) = network.queued(home, GROUP_MEMBERSHIP)
    assert pending.payload["recipient"] == f"studio/{guests[-1]}"
    assert len(network.queued(home, GROUP_EVENT)) == 65
    assert len(network.queued(home, GROUP_REPORT)) == 65
    _error(home, "group_limit", "--as", "sam", "group", "send", "ops", "new post")

    monkeypatch.setattr("callboard.cli.federation.MAX_WORK_PER_PEER", 256)
    drained = home.ok("federation", "sync", "studio")["peers"][0]["outbox"]
    assert drained == {"completed": 195, "failed": 0, "queued": 0}
    assert [post["id"] for post in studio.history(guests[-1])] == [submitted]
    assert studio.rows("SELECT count(*) FROM group_audience WHERE message_id = ?", submitted) == [
        (65,)
    ]
    deliveries = studio.as_("sam", "receipts", submitted)["receipts"]
    assert {item["recipient"]: item["delivery"]["state"] for item in deliveries} == dict.fromkeys(
        ["laptop/sam", *guests], "received"
    )


def test_replica_limits_new_members_and_copy_audiences_with_exact_replay(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    studio.join("alex")
    studio.join("guest")
    home.ok("federation", "sync", "studio")
    _create(home, "studio/alex", "studio/guest", "studio/sam")
    alex, guest, sam = network.queued(home, GROUP_MEMBERSHIP)
    monkeypatch.setattr("callboard.groups.MAX_SETTLEMENT_AUDIENCE", 2)
    network.apply("laptop", "studio", alex)
    network.apply("laptop", "studio", guest)
    with pytest.raises(ExchangeError) as admission_full:
        network.apply("laptop", "studio", sam)
    assert (admission_full.value.kind, admission_full.value.code) == ("temporary", "group_limit")

    _send(home, "a single post with three admitted recipients")
    first, second, third = network.queued(home, GROUP_EVENT)
    accepted = network.apply("laptop", "studio", first)
    network.apply("laptop", "studio", second)
    home.as_("sam", "group", "remove", "ops", "studio/alex")
    revocation = network.queued(home, GROUP_MEMBERSHIP)[-1]
    network.apply("laptop", "studio", revocation)
    network.apply("laptop", "studio", sam)
    with pytest.raises(ExchangeError) as audience_full:
        network.apply("laptop", "studio", third)
    assert (audience_full.value.kind, audience_full.value.code) == ("rejected", "audience_limit")
    assert network.apply("laptop", "studio", first) == accepted
    assert studio.rows("SELECT handle FROM group_audience ORDER BY handle") == [
        ("alex",),
        ("guest",),
    ]


def test_group_report_limit_allows_read_updates_to_known_destinations(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    submitted = _send(studio, "message with several destinations", group="laptop/ops")
    studio.ok("federation", "sync")
    reports = {report.payload["reader"]: report for report in network.queued(home, GROUP_REPORT)}

    monkeypatch.setattr("callboard.groups.MAX_SETTLEMENT_AUDIENCE", 1)
    received = reports["laptop/sam"]
    accepted = network.apply("laptop", "studio", received)
    with pytest.raises(ExchangeError) as full:
        network.apply("laptop", "studio", reports["shed/sam"])
    assert (full.value.kind, full.value.code) == ("rejected", "report_limit")
    assert network.apply("laptop", "studio", received) == accepted

    home.as_("sam", "read", LOCAL)
    updated = network.queued(home, GROUP_REPORT)[-1]
    network.apply("laptop", "studio", updated)
    (receipt,) = studio.as_("sam", "receipts", submitted)["receipts"]
    assert (receipt["recipient"], receipt["read_at"]) == ("laptop/sam", CLOCK)


@pytest.mark.parametrize("missing_grant", [False, True])
def test_queued_admission_and_copies_recover_after_the_recipient_joins(
    nodes: tuple[Network, Machine, Machine, Machine], missing_grant: bool
) -> None:
    network, home, studio, _ = nodes
    with closing(open_store(home.store)) as conn:
        replace_peer_snapshot(
            conn, "studio", (RosterEntry("late", "human"), RosterEntry("sam", "agent")), CLOCK
        )
    _create(home, "studio/late")
    original = _send(home, "post after the original admission")
    (grant,) = network.queued(home, GROUP_MEMBERSHIP)
    if missing_grant:
        home.rows("DELETE FROM federation_outbox WHERE operation = ?", GROUP_MEMBERSHIP)

    home.ok("federation", "sync")
    assert network.queued(home, GROUP_MEMBERSHIP) == [grant]
    assert len(network.queued(home, GROUP_EVENT)) == 1
    studio.join("late")
    home.ok("federation", "sync")
    assert [post["body"] for post in studio.history("late")] == [
        "post after the original admission"
    ]
    (receipt,) = home.as_("sam", "receipts", original)["receipts"]
    assert receipt["delivery"]["state"] == "received"


def test_removal_at_capacity_cancels_a_grant_that_has_not_arrived(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    posted = _send(home, "before admission arrives")
    monkeypatch.setattr("callboard.federation_store.MAX_PENDING_WORK", 1)

    home.as_("sam", "group", "remove", "ops", "studio/sam")
    (revocation,) = network.queued(home, GROUP_MEMBERSHIP)
    assert revocation.payload["active"] is False
    home.ok("federation", "sync")
    _error(studio, "not_a_member", "--as", "sam", "group", "send", "laptop/ops", "hello")
    (receipt,) = home.as_("sam", "receipts", posted)["receipts"]
    assert receipt["delivery"] == {"state": "failed", "error": "membership_ended"}


def test_fresh_removal_uses_sender_and_receiver_capacity(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    now = 60
    monkeypatch.setattr("callboard.federation_store.time", lambda: now)
    monkeypatch.setattr("callboard.federation_store.MAX_PENDING_WORK", 1)
    monkeypatch.setattr("callboard.federation_store.MAX_INTAKE_WORK", 1)

    _send(studio, "use the remaining intake", group="laptop/ops")
    remove = ("--as", "sam", "group", "remove", "laptop/ops", "shed/sam")
    _error(studio, "outbox_capacity", *remove)
    assert studio.rows("SELECT operation FROM federation_outbox") == [(GROUP_SUBMIT,)]
    studio.ok("federation", "sync")
    studio.ok(*remove)
    (proposal,) = network.queued(studio, GROUP_CHANGE)

    with pytest.raises(ExchangeError) as full:
        network.apply("studio", "laptop", proposal)
    assert (full.value.kind, full.value.code) == ("temporary", "intake_capacity")
    assert home.rows("SELECT handle FROM members ORDER BY handle") == [
        ("sam",),
        ("shed/sam",),
        ("studio/sam",),
    ]
    now += 60
    accepted = network.apply("studio", "laptop", proposal)
    assert network.apply("studio", "laptop", proposal) == accepted
    assert home.rows("SELECT handle FROM members ORDER BY handle") == [("sam",), ("studio/sam",)]
    (revocation,) = network.queued(home, GROUP_MEMBERSHIP)
    assert (revocation.payload["recipient"], revocation.payload["active"]) == ("shed/sam", False)
    assert home.rows("SELECT intake_count FROM federation_capacity") == [(1,)]


def test_full_home_outbox_leaves_room_for_a_remote_membership_grant(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    monkeypatch.setattr("callboard.federation_store.MAX_PENDING_WORK", 1)
    monkeypatch.setattr("callboard.federation_store.MAX_RELAY_WORK", 1)
    home.as_("sam", "dm", "studio/sam", "fills the home outbox")

    studio.as_("sam", "group", "add", "laptop/ops", "shed/sam")
    studio.ok("federation", "sync")
    assert studio.rows("SELECT pending_count FROM federation_capacity") == [(0,)]
    (grant,) = network.queued(home, GROUP_MEMBERSHIP)
    assert (grant.payload["recipient"], grant.payload["active"]) == ("shed/sam", True)
    assert home.rows("SELECT pending_count, relay_count FROM federation_capacity") == [(2, 1)]
    home.ok("federation", "sync", "shed")
    assert shed.rows("SELECT handle FROM members WHERE conversation_id = ?", REMOTE) == [("sam",)]
    assert home.rows("SELECT pending_count, relay_count FROM federation_capacity") == [(1, 0)]


def test_revocation_for_an_unopened_replica_supersedes_in_flight_work(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    with closing(open_store(home.store)) as conn:
        replace_peer_snapshot(conn, "studio", (RosterEntry("late", "human"),), CLOCK)
    _create(home, "studio/late")
    _send(home, "before the missing recipient was removed")
    (first_grant,) = network.queued(home, GROUP_MEMBERSHIP)
    (old_copy,) = network.queued(home, GROUP_EVENT)
    with pytest.raises(ExchangeError) as missing:
        network.apply("laptop", "studio", first_grant)
    assert (missing.value.kind, missing.value.code) == ("temporary", "missing_group_state")
    assert studio.rows("SELECT count(*) FROM group_instances") == [(0,)]

    home.as_("sam", "group", "remove", "ops", "studio/late")
    home.as_("sam", "group", "add", "ops", "studio/late")
    home.as_("sam", "group", "remove", "ops", "studio/late")
    (revocation,) = network.queued(home, GROUP_MEMBERSHIP)
    assert revocation.payload["active"] is False
    assert home.ok("federation", "sync", "studio")["peers"][0]["outbox"] == {
        "completed": 1,
        "failed": 0,
        "queued": 0,
    }
    assert studio.rows("SELECT handle, revision FROM group_revocations") == [
        ("late", revocation.payload["revision"])
    ]

    studio.join("late")
    assert network.apply("laptop", "studio", first_grant)["operation"] == GROUP_MEMBERSHIP
    with pytest.raises(ExchangeError) as ended:
        network.apply("laptop", "studio", old_copy)
    assert (ended.value.kind, ended.value.code) == ("rejected", "membership_ended")
    home.ok("federation", "sync", "studio")
    home.as_("sam", "group", "add", "ops", "studio/late")
    _send(home, "after the new admission")
    home.ok("federation", "sync", "studio")
    assert [post["body"] for post in studio.history("late")] == ["after the new admission"]


def test_sync_identifies_a_rejected_membership_request(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    queued = studio.as_("sam", "group", "add", "laptop/ops", "shed/missing")
    rejected = studio.call("federation", "sync")
    assert rejected.code == 1
    assert rejected.json()["peers"][0]["outbox"]["membership_rejections"] == [
        {
            "id": queued["id"],
            "action": "add",
            "group": REMOTE,
            "target": "shed/missing",
            "error": "unknown_handle",
        }
    ]


def _usage(machine: Machine, message: str, *argv: str) -> None:
    refused = machine.call(*argv)
    assert (refused.code, refused.json()["error"]) == (2, {"code": "usage", "message": message})


def test_force_remove_works_only_on_groups_never_shared(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    home.join("pat")
    studio.join("pat")
    shared = (
        "group:ops is shared with paired machines (home laptop);"
        " group remove --force works only on groups never shared"
    )
    _usage(home, shared, "--as", "pat", "group", "remove", "ops", "--force")
    _usage(
        studio,
        "group:laptop/ops is shared with paired machines (home laptop);"
        " group remove --force works only on groups never shared",
        "--as",
        "pat",
        "group",
        "remove",
        "laptop/ops",
        "--force",
    )
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "remove", "ops", "sam")
    home.as_("sam", "group", "create", "ops", "--members", "pat")
    _usage(
        home,
        "group:ops was shared with paired machines before;"
        " group remove --force works only on groups never shared",
        "--as",
        "pat",
        "group",
        "remove",
        "ops",
        "--force",
    )
    assert home.as_("sam", "group", "info", "ops")["group"]["name"] == "ops"


def test_leaving_a_remote_group_is_queued_at_its_home(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    left = studio.as_("sam", "group", "leave", "laptop/ops")
    assert (left["conversation"], left["handle"], left["queued"]) == (
        "group:laptop/ops",
        "sam",
        True,
    )
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    later = _send(home, "after the leave")
    assert home.rows("SELECT recipient FROM receipts WHERE message_id = ?", later) == []
    _error(studio, "not_a_member", "--as", "sam", "group", "send", "laptop/ops", "still here?")


def test_attention_decides_the_ring_of_federated_group_posts(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, shed = nodes
    home.join("lee", "lee-route")
    _create(home, "lee", "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    home.as_("lee", "attention", "group:ops", "mute")
    studio.as_("sam", "attention", "group:laptop/ops", "all")
    _send(studio, "@laptop/lee @laptop/sam status", group="laptop/ops")
    studio.ok("federation", "sync")
    pings = home.rows(
        "SELECT r.recipient, r.ping FROM receipts AS r JOIN messages AS m ON m.id = r.message_id"
        " WHERE m.body = '@laptop/lee @laptop/sam status' AND r.recipient IN ('lee', 'sam')"
        " ORDER BY r.recipient"
    )
    assert pings == [("lee", "none"), ("sam", "idle")]
    _send(home, "plain update")
    home.ok("federation", "sync")
    for node, ping in ((studio, "idle"), (shed, "none")):
        assert node.rows(
            "SELECT r.ping FROM receipts AS r JOIN messages AS m ON m.id = r.message_id"
            " WHERE m.body = 'plain update' AND r.recipient = 'sam'"
        ) == [(ping,)]


def _running(machine: Machine, *routes: str) -> None:
    sessions = [
        {"session_id": route, "harness": "claude", "agent": None, "reachable": True}
        for route in routes
    ]
    payload = {"schema_version": 1, "status": "ok", "warnings": [], "sessions": sessions}
    Path(machine.runtime.env["FAKE_BELLHOP_SESSIONS"]).write_text(
        json.dumps(payload), encoding="utf-8"
    )
    agents = {"schema_version": 1, "status": "ok", "warnings": [], "agents": []}
    Path(machine.runtime.env["FAKE_BELLHOP_AGENTS"]).write_text(
        json.dumps(agents), encoding="utf-8"
    )


def _bellhop_argv(machine: Machine) -> list[list[str]]:
    log = Path(machine.runtime.env["FAKE_BELLHOP_LOG"])
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [json.loads(line)["argv"] for line in lines]


def _bellhop_commands(machine: Machine) -> list[str]:
    log = Path(machine.runtime.env["FAKE_BELLHOP_LOG"])
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [json.loads(line)["argv"][0] for line in lines]


def _mentioned(machine: Machine, body: str) -> list[tuple[Any, ...]]:
    return machine.rows(
        "SELECT n.handle FROM mentions AS n JOIN messages AS m ON m.id = n.message_id"
        " WHERE m.body = ? ORDER BY n.handle",
        body,
    )


def test_at_all_in_a_shared_group_mentions_members_on_every_machine(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, shed = nodes
    home.join("lee", "lee-route")
    _create(home, "lee", "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(home, "@all release is out")
    home.ok("federation", "sync")
    assert _mentioned(home, "@all release is out") == [("lee",), ("shed/sam",), ("studio/sam",)]
    for node in (studio, shed):
        assert node.as_("sam", "inbox")["conversations"][0]["mentions"] == 1


def test_at_here_at_the_home_counts_members_on_other_machines_but_never_humans(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("lee", "lee-route")
    home.join("kim", "kim-route")
    home.join("nia")
    studio.join("ann")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    _create(home, "lee", "kim", "nia", "studio/sam", "studio/ann")
    home.ok("federation", "sync")
    _running(home, "lee-route")
    body = "@here device lab is free"
    _send(home, body)
    assert _mentioned(home, body) == [("lee",), ("studio/sam",)]


def test_at_here_at_the_home_keeps_other_machines_when_bellhop_fails(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    home.join("lee", "lee-route")
    _create(home, "lee", "studio/sam")
    home.ok("federation", "sync")
    failure = {"code": "internal_error", "message": "boom"}
    Path(home.runtime.env["FAKE_BELLHOP_SESSIONS"]).write_text(
        json.dumps({"schema_version": 1, "status": "error", "exit_code": 1, "error": failure}),
        encoding="utf-8",
    )
    outcome = home.call("--as", "sam", "group", "send", "ops", "@here anyone?")
    assert outcome.code == 0
    assert outcome.json()["warnings"][0] == (
        "cannot list running sessions: bellhop sessions: boom; @here mentions no one on this machine"
    )
    assert _mentioned(home, "@here anyone?") == [("studio/sam",)]


def test_at_here_from_another_machine_counts_every_agent_at_the_home(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, shed = nodes
    home.join("old", "kim-route")
    home.join("lee", "lee-route")
    home.join("kim", "kim-route")
    home.join("nia")
    _create(home, "old", "lee", "kim", "nia", "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _running(studio, "studio-route")
    body = "@here device lab is free"
    before = len(_bellhop_commands(home))
    _send(studio, body, group="laptop/ops")
    assert "sessions" not in _bellhop_commands(studio)
    studio.ok("federation", "sync")
    assert "sessions" not in _bellhop_commands(home)[before:]
    assert _mentioned(home, body) == [("kim",), ("lee",), ("sam",), ("shed/sam",)]
    home.ok("federation", "sync")
    rings = sorted(
        (argv[1], "--wake" in argv) for argv in _bellhop_argv(home)[before:] if argv[0] == "send"
    )
    assert rings == [("kim-route", False), ("laptop-route", False), ("lee-route", False)]
    assert shed.as_("sam", "inbox")["conversations"][0]["mentions"] == 1


def test_a_queued_broadcast_prints_the_plain_queued_line(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    code = run(["--as", "sam", "group", "send", "laptop/ops", "@all hi"], studio.runtime)
    out, _ = studio.capture.readouterr()
    assert (code, out) == (0, "queued cb_000000000002 to group:laptop/ops\n")


def test_at_here_from_a_recreated_local_group_counts_running_sessions(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    _create(home, "studio/sam")
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "remove", "ops", "sam")
    home.join("lee", "lee-route")
    home.join("kim", "kim-route")
    home.as_("sam", "group", "create", "ops", "--members", "lee,kim")
    _running(home, "lee-route")
    _send(home, "@here local again")
    assert _mentioned(home, "@here local again") == [("lee",)]


def test_attention_decides_the_ring_of_an_incoming_federated_direct_message(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.as_("sam", "attention", "@studio/sam", "mute")
    studio.ok("federation", "sync")
    studio.as_("sam", "dm", "laptop/sam", "quiet one")
    studio.as_("sam", "dm", "laptop/sam", "urgent one", "--now")
    studio.ok("federation", "sync")
    assert home.rows(
        "SELECT m.body, r.ping FROM receipts AS r JOIN messages AS m ON m.id = r.message_id"
        " WHERE r.recipient = 'sam' ORDER BY m.seq"
    ) == [("quiet one", "none"), ("urgent one", "now")]


def test_away_holds_rings_of_federated_posts_and_direct_messages(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("lee", "lee-route")
    _create(home, "lee", "studio/sam")
    home.ok("federation", "sync")
    home.as_("lee", "away", "upgrading")
    studio.as_("sam", "away", "restarting")
    posted = studio.as_("sam", "group", "send", "laptop/ops", "@laptop/lee status")
    assert posted["away"] == []
    studio.ok("federation", "sync")
    home.as_("lee", "dm", "studio/sam", "direct while away", "--now")
    _send(home, "@studio/sam home post", "--now")
    home.ok("federation", "sync")
    assert home.rows(
        "SELECT r.ping FROM receipts AS r JOIN messages AS m ON m.id = r.message_id"
        " WHERE m.body = '@laptop/lee status' AND r.recipient = 'lee'"
    ) == [("hold",)]
    assert studio.rows(
        "SELECT m.body, r.ping FROM receipts AS r JOIN messages AS m ON m.id = r.message_id"
        " WHERE r.recipient = 'sam' ORDER BY m.body"
    ) == [("@studio/sam home post", "hold"), ("direct while away", "hold")]
    assert studio.ok("federation", "sync")["notifications"] == 2
    rings = [
        json.loads(line)["argv"][:4]
        for line in Path(studio.runtime.env["FAKE_BELLHOP_LOG"]).read_text().splitlines()
        if json.loads(line)["argv"][0] == "send"
    ]
    assert rings == [["send", "studio-route", "--urgency", "hold"]] * 2


OPENCODE_HOME_ROUTE = "ses_d3f46b477ffeeADQSrdcZDDo7w"
OPENCODE_REPLICA_ROUTE = "ses_a1b2c3d4e5f6g7h8i9j0k1l2m3n4"


def _with_clock(network: Network, machine: Machine, clock_box: list[str]) -> Machine:
    shifted = replace(machine, runtime=replace(machine.runtime, clock=lambda: clock_box[0]))
    network.nodes[machine.name] = shifted
    return shifted


def _join_exact_opencode(machine: Machine, handle: str, route: str) -> None:
    whoami_file = Path(machine.runtime.env["HOME"]) / f"whoami-{handle}.json"
    whoami_file.write_text(
        json.dumps(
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
            }
        ),
        encoding="utf-8",
    )
    joined = replace(
        machine,
        runtime=replace(
            machine.runtime,
            env={**machine.runtime.env, "FAKE_BELLHOP_WHOAMI": str(whoami_file)},
        ),
    )
    joined.ok("join", handle, "--native-session", route)


def _write_opencode_send_fixture(machine: Machine, route: str) -> Machine:
    send_file = Path(machine.runtime.env["HOME"]) / f"send-{route}.json"
    send_file.write_text(
        json.dumps(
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
                        "session_id": route,
                        "harness": "opencode",
                        "title": None,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return replace(
        machine,
        runtime=replace(
            machine.runtime,
            env={**machine.runtime.env, "FAKE_BELLHOP_SEND": str(send_file)},
        ),
    )


def test_home_shared_post_evaluates_timed_away_against_receiver_clock_when_expired_in_transit(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    home_clock = ["2026-11-15T12:00:00Z"]
    studio_clock = ["2026-11-15T12:00:00Z"]
    home = _with_clock(network, home, home_clock)
    studio = _with_clock(network, studio, studio_clock)
    home.join("lee", "lee-route")
    _join_exact_opencode(home, "oc", OPENCODE_HOME_ROUTE)
    _create(home, "lee", "oc", "studio/sam")
    home.ok("federation", "sync")

    home.as_("lee", "away", "restarting", "--until", "2026-11-15T12:30:00Z")
    home.as_("oc", "away", "restarting", "--until", "2026-11-15T12:30:00Z")

    studio_clock[0] = "2026-11-15T12:10:00Z"
    studio.as_("sam", "group", "send", "laptop/ops", "@laptop/lee @laptop/oc delayed check")

    home_clock[0] = "2026-11-15T12:45:00Z"
    studio.ok("federation", "sync")

    assert home.rows(
        "SELECT m.created_at, gp.position > 0 FROM messages AS m"
        " JOIN group_posts AS gp ON gp.message_id = m.id WHERE m.body = ?",
        "@laptop/lee @laptop/oc delayed check",
    ) == [("2026-11-15T12:10:00Z", 1)]
    assert home.rows(
        "SELECT r.recipient, r.ping, r.ping_state FROM receipts AS r"
        " JOIN messages AS m ON m.id = r.message_id"
        " WHERE m.body = ? AND r.recipient IN ('lee', 'oc') ORDER BY r.recipient",
        "@laptop/lee @laptop/oc delayed check",
    ) == [("lee", "idle", "pending"), ("oc", "idle", "pending")]

    before = len(_bellhop_argv(home))
    oc_ready_home = _write_opencode_send_fixture(home, OPENCODE_HOME_ROUTE)
    assert oc_ready_home.ok("federation", "sync")["notifications"] == 2
    sends = [argv for argv in _bellhop_argv(home)[before:] if argv[0] == "send"]
    by_target = {argv[-1] if argv[1] == "--session-only" else argv[1]: argv for argv in sends}
    assert sorted(by_target) == ["lee-route", OPENCODE_HOME_ROUTE]
    assert "--session-only" not in by_target["lee-route"]
    assert by_target["lee-route"][by_target["lee-route"].index("--urgency") + 1] == "idle"
    assert by_target[OPENCODE_HOME_ROUTE][1] == "--session-only"
    assert (
        by_target[OPENCODE_HOME_ROUTE][by_target[OPENCODE_HOME_ROUTE].index("--urgency") + 1]
        == "idle"
    )


def test_home_shared_post_holds_or_suppresses_when_receiver_still_away_despite_ahead_author_clock(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    home_clock = ["2026-11-15T12:00:00Z"]
    studio_clock = ["2026-11-15T12:00:00Z"]
    home = _with_clock(network, home, home_clock)
    studio = _with_clock(network, studio, studio_clock)
    home.join("lee", "lee-route")
    _join_exact_opencode(home, "oc", OPENCODE_HOME_ROUTE)
    studio.join("hum")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    _create(home, "lee", "oc", "studio/sam", "studio/hum")
    home.ok("federation", "sync")
    home.config.write_text(
        home.config.read_text(encoding="utf-8")
        + '\n\n[[away.allow_group_rings]]\nsender = "hum"\ngroup = "ops"\nrecipient = "lee"\n',
        encoding="utf-8",
    )

    home.as_("lee", "away", "upgrading", "--until", "2026-11-15T12:30:00Z")
    home.as_("oc", "away", "upgrading", "--until", "2026-11-15T12:30:00Z")

    studio_clock[0] = "2026-11-15T12:40:00Z"
    studio.as_("hum", "group", "send", "laptop/ops", "@laptop/lee @laptop/oc skewed check", "--now")

    home_clock[0] = "2026-11-15T12:05:00Z"
    studio.ok("federation", "sync")

    assert home.rows(
        "SELECT m.created_at, gp.position > 0 FROM messages AS m"
        " JOIN group_posts AS gp ON gp.message_id = m.id WHERE m.body = ?",
        "@laptop/lee @laptop/oc skewed check",
    ) == [("2026-11-15T12:40:00Z", 1)]
    assert home.rows(
        "SELECT r.recipient, r.ping, r.ping_state FROM receipts AS r"
        " JOIN messages AS m ON m.id = r.message_id"
        " WHERE m.body = ? AND r.recipient IN ('lee', 'oc') ORDER BY r.recipient",
        "@laptop/lee @laptop/oc skewed check",
    ) == [("lee", "hold", "pending"), ("oc", "none", None)]


def test_replica_receipt_evaluates_timed_away_against_receiver_clock_when_expired_in_transit(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    home_clock = ["2026-11-15T12:00:00Z"]
    studio_clock = ["2026-11-15T12:00:00Z"]
    home = _with_clock(network, home, home_clock)
    studio = _with_clock(network, studio, studio_clock)
    _join_exact_opencode(studio, "oc", OPENCODE_REPLICA_ROUTE)
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    _create(home, "studio/sam", "studio/oc")
    home.ok("federation", "sync")

    studio.as_("sam", "away", "restarting", "--until", "2026-11-15T12:30:00Z")
    studio.as_("oc", "away", "restarting", "--until", "2026-11-15T12:30:00Z")

    home_clock[0] = "2026-11-15T12:10:00Z"
    _send(home, "@studio/sam @studio/oc delayed replica check")

    studio_clock[0] = "2026-11-15T12:45:00Z"
    home.ok("federation", "sync")

    assert studio.rows(
        "SELECT m.created_at, gp.position > 0 FROM messages AS m"
        " JOIN group_posts AS gp ON gp.message_id = m.id WHERE m.body = ?",
        "@studio/sam @studio/oc delayed replica check",
    ) == [("2026-11-15T12:10:00Z", 1)]
    assert studio.rows(
        "SELECT r.recipient, r.ping, r.ping_state FROM receipts AS r"
        " JOIN messages AS m ON m.id = r.message_id"
        " WHERE m.body = ? AND r.recipient IN ('oc', 'sam') ORDER BY r.recipient",
        "@studio/sam @studio/oc delayed replica check",
    ) == [("oc", "idle", "pending"), ("sam", "idle", "pending")]

    before = len(_bellhop_argv(studio))
    oc_ready_studio = _write_opencode_send_fixture(studio, OPENCODE_REPLICA_ROUTE)
    assert oc_ready_studio.ok("federation", "sync")["notifications"] == 2
    sends = [argv for argv in _bellhop_argv(studio)[before:] if argv[0] == "send"]
    by_target = {argv[-1] if argv[1] == "--session-only" else argv[1]: argv for argv in sends}
    assert sorted(by_target) == [OPENCODE_REPLICA_ROUTE, "studio-route"]
    assert by_target[OPENCODE_REPLICA_ROUTE][1] == "--session-only"
    assert (
        by_target[OPENCODE_REPLICA_ROUTE][by_target[OPENCODE_REPLICA_ROUTE].index("--urgency") + 1]
        == "idle"
    )
    assert "--session-only" not in by_target["studio-route"]
    assert by_target["studio-route"][by_target["studio-route"].index("--urgency") + 1] == "idle"


def test_replica_receipt_holds_or_suppresses_when_receiver_still_away_despite_ahead_author_clock(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    home_clock = ["2026-11-15T12:00:00Z"]
    studio_clock = ["2026-11-15T12:00:00Z"]
    home = _with_clock(network, home, home_clock)
    studio = _with_clock(network, studio, studio_clock)
    _join_exact_opencode(studio, "oc", OPENCODE_REPLICA_ROUTE)
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    _create(home, "studio/sam", "studio/oc")
    home.ok("federation", "sync")

    studio.as_("sam", "away", "upgrading", "--until", "2026-11-15T12:30:00Z")
    studio.as_("oc", "away", "upgrading", "--until", "2026-11-15T12:30:00Z")

    home_clock[0] = "2026-11-15T12:40:00Z"
    _send(home, "@studio/sam @studio/oc skewed replica check", "--now")

    studio_clock[0] = "2026-11-15T12:05:00Z"
    home.ok("federation", "sync")

    assert studio.rows(
        "SELECT m.created_at, gp.position > 0 FROM messages AS m"
        " JOIN group_posts AS gp ON gp.message_id = m.id WHERE m.body = ?",
        "@studio/sam @studio/oc skewed replica check",
    ) == [("2026-11-15T12:40:00Z", 1)]
    assert studio.rows(
        "SELECT r.recipient, r.ping, r.ping_state FROM receipts AS r"
        " JOIN messages AS m ON m.id = r.message_id"
        " WHERE m.body = ? AND r.recipient IN ('oc', 'sam') ORDER BY r.recipient",
        "@studio/sam @studio/oc skewed replica check",
    ) == [("oc", "none", None), ("sam", "hold", "pending")]


def test_shared_group_at_here_verifies_exact_opencode_for_local_author_and_keeps_remote_routes_none(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("lee", "lee-route")
    _join_exact_opencode(home, "oc", OPENCODE_HOME_ROUTE)
    _create(home, "lee", "oc", "studio/sam")
    home.ok("federation", "sync")

    Path(home.runtime.env["FAKE_BELLHOP_SESSIONS"]).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "sessions": [
                    {
                        "session_id": "lee-route",
                        "harness": "claude",
                        "agent": None,
                        "reachable": True,
                    },
                    {
                        "session_id": "other-session",
                        "harness": "claude",
                        "agent": OPENCODE_HOME_ROUTE,
                        "reachable": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    Path(home.runtime.env["FAKE_BELLHOP_AGENTS"]).write_text(
        json.dumps({"schema_version": 1, "status": "ok", "warnings": [], "agents": []}),
        encoding="utf-8",
    )
    _send(home, "@here collision check")
    assert _mentioned(home, "@here collision check") == [("lee",), ("studio/sam",)]

    Path(home.runtime.env["FAKE_BELLHOP_SESSIONS"]).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "sessions": [
                    {
                        "session_id": "lee-route",
                        "harness": "claude",
                        "agent": None,
                        "reachable": True,
                    },
                    {
                        "session_id": OPENCODE_HOME_ROUTE,
                        "harness": "opencode",
                        "agent": None,
                        "reachable": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    _send(home, "@here positive control")
    assert _mentioned(home, "@here positive control") == [("lee",), ("oc",), ("studio/sam",)]

    before = len(_bellhop_commands(home))
    _send(studio, "@here from remote", group="laptop/ops")
    studio.ok("federation", "sync")
    assert "sessions" not in _bellhop_commands(home)[before:]
    assert _mentioned(home, "@here from remote") == [("lee",), ("oc",), ("sam",)]


def test_thread_replies_reach_only_followers_on_every_machine(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, shed = nodes
    home.join("lee", "lee-route")
    _create(home, "lee", "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    root = _send(home, "Tag 0.2", "--thread", "Tag 0.2")
    home.ok("federation", "sync")
    (studio_root,) = studio.history("sam")
    _send(studio, "I can tag it", "--reply-to", studio_root["id"], group="laptop/ops")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")

    def unread(machine: Machine, handle: str) -> list[tuple[str, str]]:
        return machine.rows(
            "SELECT m.body, r.ping FROM receipts AS r JOIN messages AS m ON m.id = r.message_id"
            " WHERE r.recipient = ? AND r.read_at IS NULL AND m.thread_id IS NOT NULL",
            handle,
        )

    assert unread(home, "sam") == [("I can tag it", "idle")]
    assert unread(home, "lee") == []
    assert unread(shed, "sam") == []
    (shed_root,) = shed.history("sam")
    assert shed.as_("sam", "thread", shed_root["id"], "--follow")["following"] is True
    _send(home, "thanks", "--reply-to", root)
    home.ok("federation", "sync")
    assert unread(shed, "sam") == [("thanks", "idle")]
    assert unread(studio, "sam") == [("thanks", "idle")]
    assert unread(home, "lee") == []


def test_a_follower_on_the_home_machine_who_is_away_is_reported(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    home.join("lee", "lee-route")
    _create(home, "lee", "studio/sam")
    root = _send(home, "Tag 0.2", "--thread", "Tag 0.2")
    home.as_("sam", "away", "restarting", "--for", "30m")
    reply = home.as_("lee", "group", "send", "ops", "done", "--reply-to", root)
    assert [item["handle"] for item in reply["away"]] == ["sam"]


def test_a_reply_whose_thread_is_hidden_reaches_a_replica_without_its_parent(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, shed = nodes
    shed.join("guest")
    home.ok("federation", "sync", "shed")
    _create(home, "studio/sam")
    before = _send(home, "before guest", "--thread", "Plan")
    home.as_("sam", "group", "add", "ops", "shed/guest")
    kept = _send(home, "guest sees this", "--reply-to", before)
    _send(home, "and this", "--reply-to", kept)
    home.ok("federation", "sync")
    history = shed.history("guest")
    assert [(item["body"], item["parent_id"], item.get("thread_id")) for item in history] == [
        ("guest sees this", None, None),
        ("and this", None, None),
    ]


def _rings(machine: Machine) -> list[tuple[str, str]]:
    log = Path(machine.runtime.env["FAKE_BELLHOP_LOG"])
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return [(entry["argv"][1], entry["stdin"]) for entry in entries if entry["argv"][0] == "send"]


def test_a_late_member_sees_a_hidden_threads_replies_as_main_stream_messages(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    home.join("lee", "lee-route")
    _create(home, "studio/sam")
    before = _send(home, "before lee", "--thread", "Plan")
    home.as_("sam", "group", "add", "ops", "lee")
    kept = _send(home, "@lee lee sees this", "--reply-to", before)
    assert _rings(home)[-1] == (
        "lee-route",
        f"callboard {kept} group ops from sam: @lee lee sees this",
    )
    refused = home.call("--as", "lee", "thread", kept, "--follow")
    assert (refused.code, refused.json()["error"]["message"]) == (
        2,
        "--follow and --unfollow apply to a thread whose first message you can read",
    )
    shown = home.as_("lee", "thread", kept, "--peek")
    assert shown["root"] == kept
    assert "following" not in shown
    reply = home.as_("lee", "group", "send", "ops", "answer", "--reply-to", kept)
    assert reply["message"]["parent_id"] == kept
    assert "thread_id" not in reply["message"]
    history = home.history("lee", LOCAL)
    assert [item["body"] for item in history] == ["@lee lee sees this", "answer"]


def test_a_remote_root_gives_no_subject_to_local_or_remote_thread_rings(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("lee", "lee-route")
    _create(home, "lee", "studio/sam")
    home.ok("federation", "sync")
    _send(studio, "details", "--thread", "Remote plan", group="laptop/ops")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    (root,) = home.history("lee", LOCAL)
    home.as_("lee", "thread", root["id"], "--follow")
    local = _send(home, "ok", "--reply-to", root["id"])
    assert _rings(home)[-1] == ("lee-route", f"callboard {local} thread in group ops from sam: ok")
    home.ok("federation", "sync")
    studio.ok("federation", "sync")
    (studio_root, studio_reply) = studio.thread("sam", studio.history("sam")[0]["id"])
    assert _rings(studio)[-1] == (
        "studio-route",
        (
            f"callboard {studio_reply['id']} remote thread in group laptop/ops from laptop/sam;"
            f" read: callboard thread {studio_root['id']}"
        ),
    )


def test_a_reply_whose_chain_skips_a_message_reaches_a_replica_without_its_parent(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, shed = nodes
    _create(home, "shed/sam")
    root = _send(home, "root", "--thread", "Plan")
    home.ok("federation", "sync")
    home.as_("sam", "group", "remove", "ops", "shed/sam")
    missing = _send(home, "while sam was away", "--reply-to", root)
    home.as_("sam", "group", "add", "ops", "shed/sam")
    middle = _send(home, "middle", "--reply-to", missing)
    _send(home, "last", "--reply-to", middle)
    home.ok("federation", "sync")
    rows = shed.rows("SELECT body, parent_id, thread_id FROM messages ORDER BY seq")
    assert rows == [("Plan\n\nroot", None, None), ("middle", None, None), ("last", None, None)]


def test_a_blind_members_own_reply_leaves_the_thread_it_cannot_see(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, shed = nodes
    shed.join("guest")
    home.ok("federation", "sync", "shed")
    _create(home, "studio/sam")
    before = _send(home, "before guest", "--thread", "Plan")
    home.as_("sam", "group", "add", "ops", "shed/guest")
    _send(home, "guest sees this", "--reply-to", before)
    home.ok("federation", "sync")
    (kept,) = shed.history("guest")
    _send(shed, "my answer", "--reply-to", kept["id"], actor="guest", group="laptop/ops")
    shed.ok("federation", "sync")
    home.ok("federation", "sync")
    rows = shed.rows("SELECT body, parent_id, thread_id FROM messages ORDER BY seq")
    assert rows == [("guest sees this", None, None), ("my answer", None, None)]
    assert [item["body"] for item in shed.history("guest")] == ["guest sees this", "my answer"]


@pytest.mark.parametrize("body", ['["shed", "studio"]', "shed,studio"])
def test_redaction_does_not_recreate_body_from_peer_list(
    nodes: tuple[Network, Machine, Machine, Machine], body: str
) -> None:
    _, home, _, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(shed, body, group="laptop/ops")
    shed.ok("federation", "sync")
    (message_id,) = home.rows(
        "SELECT message_id FROM message_origins WHERE relay_peer = ?", "shed"
    )[0]
    preview = home.call("admin", "redact", message_id)
    assert preview.code == 0
    assert preview.json()["peer_locations"] == []
    assert body not in preview.out + preview.err
    applied = home.call("admin", "redact", message_id, "--apply", "--acknowledge-maintenance")
    assert applied.json()["peer_locations"] == []
    assert body not in applied.out + applied.err
    [(saved,)] = home.rows(
        "SELECT peer_locations FROM message_redactions WHERE message_id = ?", message_id
    )
    assert body not in saved


def test_federation_outbound_with_group_writable_data_ancestor(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync", "studio")
    ancestor = home.store.parent.parent
    previous = ancestor.stat().st_mode & 0o777
    ancestor.chmod(0o775)
    try:
        _send(home, "harmless synthetic message")
        home.ok("federation", "sync", "studio")
        assert [item["body"] for item in studio.history("sam")] == ["harmless synthetic message"]
    finally:
        ancestor.chmod(previous)


DELETED = "message_deleted"
DELETED_UNCONFIRMED = "message_deleted_unconfirmed"


@pytest.fixture
def allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("callboard.cli.context.screen", "callboard.cli.federation.screen"):
        monkeypatch.setattr(
            name, lambda *_: ScreenResult("allow", "test/model", 0.01, "instruction_subversion")
        )


def _delete(node: Machine, message_id: str) -> dict[str, Any]:
    if "[security]" not in node.config.read_text(encoding="utf-8"):
        _enable_receiver_screening(node)
    acting = replace(node, runtime=replace(node.runtime, stdin=lambda: "sent by mistake"))
    acting.ok("admin", "delete", message_id, "--acknowledge-operator")
    found: dict[str, Any] = node.ok("admin", "deletion", message_id)["deletion"]
    return found


def _bodies(frames: Sequence[Frame]) -> str:
    return json.dumps([frame.request.payload for frame in frames])


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("target", ["dm", "home-group", "replica-group"])
def test_deleting_a_queued_message_cancels_it_and_reports_waiting_replies_as_failed(
    nodes: tuple[Network, Machine, Machine, Machine], target: str
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    source, dest = (studio, home) if target == "replica-group" else (home, studio)
    argv = {
        "dm": ("dm", "studio/sam"),
        "home-group": ("group", "send", "ops"),
        "replica-group": ("group", "send", "laptop/ops"),
    }[target]
    withdrawn = source.as_("sam", *argv, "synthetic canary")["message"]["id"]
    reply = source.as_("sam", *argv, "waiting reply", "--reply-to", withdrawn)["message"]["id"]
    nested = source.as_("sam", *argv, "nested reply", "--reply-to", reply)["message"]["id"]
    source.as_("sam", *argv, "unrelated message")
    before = source.rows(
        "SELECT payload FROM federation_outbox WHERE coalesce(message_id, submission) != ?",
        withdrawn,
    )
    found = _delete(source, withdrawn)
    assert (found["queued_canceled"], found["queued_unidentified"]) == (1, 0)
    assert source.rows("SELECT payload FROM federation_outbox") == before
    peer = "laptop" if target == "replica-group" else "studio/sam"
    assert found["waiting_replies"] == [
        {"message_id": item, "sender": "sam", "recipient": peer, "state": "expected_to_fail"}
        for item in (reply, nested)
    ]
    network.frames.clear()
    synced = source.call("federation", "sync")
    assert (synced.code, synced.json()["error"]["code"]) == (1, "federation_failed")
    assert '"failed": 2' in synced.out
    sent = _bodies(network.frames)
    assert [text in sent for text in ("canary", "waiting reply", "nested reply", "unrelated")] == [
        False,
        False,
        False,
        True,
    ]
    assert dest.rows("SELECT body FROM messages") == [("unrelated message",)]
    later = source.ok("admin", "deletion", withdrawn)["deletion"]["waiting_replies"]
    assert [(item["message_id"], item["state"]) for item in later] == [
        (reply, "failed"),
        (nested, "failed"),
    ]
    table, state = (
        ("group_posts", "submission")
        if target == "replica-group"
        else ("federation_deliveries", "state")
    )
    for waiting in (reply, nested):
        assert source.rows(f"SELECT {state}, error FROM {table} WHERE message_id = ?", waiting) == [  # noqa: S608
            ("failed", "parent_delivery_failed")
        ]
    assert source.rows("SELECT parent_id FROM messages WHERE id = ?", reply) == [(withdrawn,)]
    assert source.rows("SELECT count(*) FROM federation_outbox") == [(0,)]
    conversation = {"dm": "dm:sam:studio/sam", "home-group": LOCAL, "replica-group": REMOTE}[target]
    shown = source.ok("admin", "message-status", conversation, reply)["updates"][0]
    assert "parent_delivery_failed" in json.dumps(shown)


@pytest.mark.usefixtures("allowed")
def test_a_group_reply_below_a_deleted_root_is_never_sent_as_a_new_thread(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, _, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    network.lose_next_ack = GROUP_EVENT
    root = _send(home, "synthetic canary")
    home.call("federation", "sync")
    with closing(open_store(home.store)) as conn:
        conn.execute("UPDATE federation_deliveries SET dispatch = 'started'")
    middle = _send(home, "answered in between", "--reply-to", root)
    late = _send(home, "below the root", "--reply-to", middle)
    with closing(open_store(home.store)) as conn:
        conn.execute("DELETE FROM federation_outbox WHERE message_id = ?", (middle,))
        conn.execute("DELETE FROM federation_deliveries WHERE message_id = ?", (middle,))
    _delete(home, root)
    network.frames.clear()
    assert home.call("federation", "sync").code == 1
    assert "below the root" not in _bodies(network.frames)
    assert home.rows(
        "SELECT state, error FROM federation_deliveries WHERE message_id = ?", late
    ) == [("failed", "parent_delivery_failed")]


def test_a_group_reply_to_a_parent_that_failed_for_another_reason_is_still_sent(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    parent = _send(home, "refused by the peer")
    _send(home, "reply to a refused post", "--reply-to", parent)
    with closing(open_store(home.store)) as conn:
        conn.execute("DELETE FROM federation_outbox WHERE message_id = ?", (parent,))
        conn.execute(
            "UPDATE federation_deliveries SET state = 'failed', error = 'screening_rejected'"
            " WHERE message_id = ?",
            (parent,),
        )
    home.ok("federation", "sync")
    assert studio.rows("SELECT body, parent_id FROM messages") == [
        ("reply to a refused post", None)
    ]


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("target", ["dm", "home-group", "replica-group"])
def test_a_reply_keeps_its_remote_link_when_the_deleted_parent_had_arrived(
    nodes: tuple[Network, Machine, Machine, Machine], target: str
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    source, dest = (studio, home) if target == "replica-group" else (home, studio)
    argv = {
        "dm": ("dm", "studio/sam"),
        "home-group": ("group", "send", "ops"),
        "replica-group": ("group", "send", "laptop/ops"),
    }[target]
    parent = source.as_("sam", *argv, "arrived first")["message"]["id"]
    source.ok("federation", "sync")
    _delete(source, parent)
    source.as_("sam", *argv, "reply after the deletion", "--reply-to", parent)
    source.ok("federation", "sync")
    assert dest.rows(
        "SELECT p.body FROM messages AS m JOIN messages AS p ON p.id = m.parent_id"
        " WHERE m.body = 'reply after the deletion'"
    ) == [("arrived first",)]


@pytest.mark.parametrize(
    ("reported", "final"),
    [
        (DELETED_UNCONFIRMED, ("received", None)),
        (DELETED, ("failed", DELETED)),
        ("parent_delivery_failed", ("failed", "parent_delivery_failed")),
    ],
)
def test_a_late_receipt_corrects_only_an_unconfirmed_deletion_report(
    nodes: tuple[Network, Machine, Machine, Machine],
    reported: str,
    final: tuple[str, str | None],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(studio, "relayed", group=REMOTE.removeprefix("group:"))
    for _ in range(3):
        studio.ok("federation", "sync")
        home.ok("federation", "sync")
    payload = next(
        frame.request.payload
        for frame in reversed(network.frames)
        if frame.request.operation == GROUP_REPORT and frame.request.payload["reader"] == "shed/sam"
    )
    with closing(open_store(studio.store)) as conn:
        conn.execute("UPDATE group_reports SET state = 'queued', error = NULL, read_at = NULL")
    for state, error in (("failed", reported), ("received", None)):
        change = {"state": state, "error": error, "read_at": None}
        network.apply("laptop", "studio", Request(GROUP_REPORT, {**payload, **change}))
    assert studio.rows("SELECT state, error FROM group_reports WHERE reader = 'shed/sam'") == [
        final
    ]


@pytest.mark.usefixtures("allowed")
def test_a_copy_never_sent_is_told_apart_from_one_that_may_have_arrived(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    unsent = home.as_("sam", "dm", "studio/sam", "never sent")["message"]["id"]
    first, author = _delete(home, unsent)["recipients"][::-1]
    assert (author["recipient"], author["evidence"]) == ("sam", "author")
    assert (first["evidence"], first["detail"], first["notice"]) == (
        "none",
        "canceled_before_send",
        None,
    )
    assert home.rows("SELECT state, error FROM federation_deliveries") == [("failed", DELETED)]

    network.lose_next_ack = "deliver_dm"
    arrived = home.as_("sam", "dm", "studio/sam", "arrived without an answer")["message"]["id"]
    home.call("federation", "sync")
    found = _delete(home, arrived)
    (second,) = [item for item in found["recipients"] if item["evidence"] != "author"]
    assert (second["evidence"], second["detail"]) == ("uncertain", "peer_copy")
    assert found["peer_locations"] == ["studio"]
    assert home.rows(
        "SELECT state, error, dispatch FROM federation_deliveries WHERE message_id = ?", arrived
    ) == [("failed", DELETED_UNCONFIRMED, "canceled")]
    assert [body for (body,) in studio.rows("SELECT body FROM messages")] == [
        "arrived without an answer"
    ]


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("target", ["dm", "home-group", "replica-group"])
def test_deleting_during_the_exchange_records_the_late_acknowledgement(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    source = studio if target == "replica-group" else home
    argv = {
        "dm": ("dm", "studio/sam"),
        "home-group": ("group", "send", "ops"),
        "replica-group": ("group", "send", "laptop/ops"),
    }[target]
    operation = {"dm": "deliver_dm", "home-group": GROUP_EVENT, "replica-group": GROUP_SUBMIT}
    sent = source.as_("sam", *argv, "synthetic canary")["message"]["id"]
    real = network.exchange
    seen: list[dict[str, Any]] = []

    def delete_midway(peer: Peer, machine: str, name: str, *args: Any, **kw: Any) -> object:
        reply = real(peer, machine, name, *args, **kw)
        if name == operation[target] and not seen:
            seen.append(_delete(source, sent))
        return reply

    monkeypatch.setattr("callboard.cli.federation.exchange", delete_midway)
    source.ok("federation", "sync")
    assert len(seen) == 1
    assert [item["evidence"] for item in seen[0]["recipients"] if "/" in item["recipient"]] in (
        ["uncertain"],
        [],
    )
    table = "group_posts" if target == "replica-group" else "federation_deliveries"
    column = "submission" if target == "replica-group" else "state"
    assert source.rows(f"SELECT {column}, error FROM {table}") == [("received", None)]  # noqa: S608
    assert "synthetic canary" not in json.dumps(source.rows("SELECT body FROM messages"))


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("target", ["dm", "home-group", "replica-group"])
def test_a_deletion_before_the_send_claim_stops_the_original(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    source, dest = (studio, home) if target == "replica-group" else (home, studio)
    if target == "dm":
        sent = source.as_("sam", "dm", "studio/sam", "synthetic canary")["message"]["id"]
    else:
        sent = _send(source, "synthetic canary", group="ops" if source is home else "laptop/ops")
    operation = {"dm": "deliver_dm", "home-group": GROUP_EVENT, "replica-group": GROUP_SUBMIT}
    real = next_work

    def delete_after_selection(*args: Any, **kwargs: Any) -> Work | None:
        work = real(*args, **kwargs)
        if work is not None and work.request.operation == operation[target]:
            _delete(source, sent)
        return work

    monkeypatch.setattr("callboard.federation.next_work", delete_after_selection)
    network.frames.clear()
    source.ok("federation", "sync")
    assert source.rows("SELECT count(*) FROM message_deletions") == [(1,)]
    assert "synthetic canary" not in _bodies(network.frames)
    assert dest.rows("SELECT count(*) FROM messages") == [(0,)]


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("group", [False, True])
def test_a_replayed_delivery_does_not_restore_a_deleted_message(
    nodes: tuple[Network, Machine, Machine, Machine], group: bool
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    argv = (
        ("group", "send", "ops", "@studio/sam synthetic canary")
        if group
        else (
            "dm",
            "studio/sam",
            "synthetic canary",
        )
    )
    network.frames.clear()
    home.as_("sam", *argv)
    home.ok("federation", "sync")
    ((local,),) = studio.rows("SELECT id FROM messages")
    _delete(studio, local)
    before = studio.rows("SELECT * FROM receipts")
    for frame in [item for item in network.frames if item.dst == "studio"]:
        if "synthetic canary" in json.dumps(frame.request.payload):
            network.apply(frame.src, frame.dst, frame.request)
    ((body,),) = studio.rows("SELECT body FROM messages")
    assert body.startswith("[deleted]\nby the local operator")
    assert studio.rows("SELECT * FROM receipts") == before
    assert studio.rows("SELECT count(*) FROM message_deletions") == [(1,)]


@pytest.mark.usefixtures("allowed")
def test_a_new_member_of_a_replica_is_not_rung_for_a_deleted_post(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    studio.join("lee", "lee-route")
    home.ok("federation", "sync")
    _create(home, "studio/sam", "studio/lee")
    home.ok("federation", "sync")
    _send(home, "@studio/sam @studio/lee synthetic canary")
    network.frames.clear()
    held: list[Frame] = []
    real = network.apply

    def hold_lee(src: str, dst: str, request: Request) -> dict[str, object]:
        if request.payload.get("recipient") == "studio/lee" and request.operation == GROUP_EVENT:
            held.append(Frame(src, dst, request))
            raise ExchangeError("temporary", "later", code="missing_parent")
        return real(src, dst, request)

    network.apply = hold_lee  # type: ignore[method-assign]
    home.ok("federation", "sync")
    ((local,),) = studio.rows("SELECT id FROM messages")
    _delete(studio, local)
    real(held[0].src, held[0].dst, held[0].request)
    assert studio.rows("SELECT ping, ping_state FROM receipts WHERE recipient = 'lee'") == [
        ("none", None)
    ]


@pytest.mark.usefixtures("allowed")
def test_unidentified_queue_rows_are_reported_and_left_alone(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    sent = home.as_("sam", "dm", "studio/sam", "synthetic canary")["message"]["id"]
    with closing(open_store(home.store)) as conn:
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload)"
            " VALUES ('studio', 'deliver_dm', 'not json')"
        )
    found = _delete(home, sent)
    assert (found["queued_canceled"], found["queued_unidentified"]) == (1, 1)
    assert found["peer_locations_complete"] is False
    assert home.rows("SELECT payload FROM federation_outbox") == [("not json",)]


@pytest.mark.usefixtures("allowed")
def test_a_sender_sees_only_how_many_of_their_own_replies_are_affected(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    home.join("lee", "2e2042a9-937c-4e03-ba25-74b5ba14a58f")
    _create(home, "lee", "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    root = _send(home, "synthetic canary", actor="lee")
    _send(home, "from the author", "--reply-to", root, actor="lee")
    _send(home, "from somebody else", "--reply-to", root)
    _enable_receiver_screening(home)
    env = {**home.runtime.env, "FAKE_BELLHOP_WHOAMI": "whoami.json"}
    acting = replace(home, runtime=replace(home.runtime, env=env, stdin=lambda: "by mistake"))
    result = acting.ok("delete", root)
    assert result["own_waiting_replies"] == {"expected_to_fail": 1, "failed": 0}
    assert not {"studio", "shed", "sam"} & set(re.findall(r"[a-z]+", json.dumps(result)))
    assert home.call("federation", "sync").code == 1
    assert acting.ok("delete", root)["own_waiting_replies"] == {"expected_to_fail": 0, "failed": 1}


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("target", ["dm", "home-group", "replica-group"])
@pytest.mark.parametrize("read_first", [False, True])
def test_only_a_read_of_the_original_is_reported_to_the_author(
    nodes: tuple[Network, Machine, Machine, Machine], target: str, read_first: bool
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    author, reader = (studio, home) if target == "home-group" else (home, studio)
    argv = {
        "dm": ("dm", "studio/sam"),
        "home-group": ("group", "send", "laptop/ops"),
        "replica-group": ("group", "send", "ops"),
    }[target]
    ref = {"dm": "@laptop/sam", "home-group": LOCAL, "replica-group": REMOTE}[target]
    sent = author.as_("sam", *argv, "synthetic canary")["message"]["id"]
    for _ in range(2):
        author.ok("federation", "sync")
        reader.ok("federation", "sync")
    ((local,),) = reader.rows("SELECT id FROM messages")
    network.frames.clear()
    if read_first:
        assert len(reader.as_("sam", "read", ref)["messages"]) == 1
    _delete(reader, local)
    if not read_first:
        (shown,) = reader.as_("sam", "read", ref)["messages"]
        assert shown["deleted"] is True
    assert reader.as_("sam", "inbox")["conversations"] == []
    for _ in range(2):
        reader.ok("federation", "sync")
        author.ok("federation", "sync")
    reads = [
        frame
        for frame in network.frames
        if frame.src == reader.name
        and (
            frame.request.operation in (READ_ACK, GROUP_READ)
            or frame.request.payload.get("read_at") is not None
        )
    ]
    assert len(reads) == (1 if read_first else 0)
    peer = f"{reader.name}/sam"
    shown_to_author = author.as_("sam", "receipts", sent)["receipts"]
    (receipt,) = [item for item in shown_to_author if item["recipient"] == peer]
    assert (receipt["read_at"] is not None) is read_first


@pytest.mark.usefixtures("allowed")
def test_a_remote_author_is_listed_and_never_contacted(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    home.as_("sam", "dm", "studio/sam", "synthetic canary")
    home.ok("federation", "sync")
    ((local,),) = studio.rows("SELECT id FROM messages")
    network.frames.clear()
    found = _delete(studio, local)
    (author,) = [item for item in found["recipients"] if item["evidence"] == "author"]
    assert (author["recipient"], author["notice"], author["notice_detail"]) == (
        "laptop/sam",
        "skipped",
        "no_local_agent",
    )
    studio.ok("federation", "sync")
    assert "deleted" not in _bodies(network.frames)


@pytest.mark.usefixtures("allowed")
def test_a_later_group_report_leaves_out_a_tombstone_read(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    _send(studio, "synthetic canary", group="laptop/ops")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    ((local,),) = home.rows("SELECT id FROM messages")
    _delete(home, local)
    home.as_("sam", "read", LOCAL)
    with closing(open_store(home.store)) as conn:
        report_group_delivery(conn, DeliveryKey(local, "sam"))
    reported = [request.payload["read_at"] for request in network.queued(home, GROUP_REPORT)]
    assert reported == [None]


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("author", ["home", "peer"])
def test_a_blocked_reply_fails_for_one_peer_and_reaches_the_others_linked(
    nodes: tuple[Network, Machine, Machine, Machine], author: str
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    root = _send(home, "arrived at one peer")
    network.offline.add("studio")
    home.call("federation", "sync")
    assert shed.rows("SELECT body FROM messages") == [("arrived at one peer",)]
    _delete(home, root)
    network.offline.clear()
    if author == "home":
        writer, reply = home, _send(home, "a reply", "--reply-to", root)
    else:
        ((seen,),) = shed.rows("SELECT id FROM messages")
        writer, reply = shed, _send(shed, "a reply", "--reply-to", seen, group="laptop/ops")
        shed.ok("federation", "sync")
    assert home.call("federation", "sync").code == 1
    home.ok("federation", "sync")
    linked = (
        "SELECT p.body FROM messages AS m JOIN messages AS p ON p.id = m.parent_id"
        " WHERE m.body = 'a reply'"
    )
    assert shed.rows(linked) == [("arrived at one peer",)]
    assert studio.rows("SELECT count(*) FROM messages") == [(0,)]
    ref = LOCAL if author == "home" else REMOTE
    (shown,) = [
        item for item in writer.ok("admin", "history", ref)["messages"] if item["id"] == reply
    ]
    deliveries = {item["recipient"]: item["delivery"] for item in shown["deliveries"]}
    assert deliveries["studio/sam"] == {"state": "failed", "error": "parent_delivery_failed"}
    assert deliveries["shed/sam" if author == "home" else "laptop/sam"]["state"] == "received"


def _evidence(node: Machine, message_id: str, reader: str) -> tuple[str, str, str | None]:
    found = node.ok("admin", "deletion", message_id)["deletion"]["recipients"]
    (item,) = [item for item in found if item["recipient"] == reader]
    return item["evidence"], item["detail"], item["notice_detail"]


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("target", ["dm", "home-group", "relayed-group"])
@pytest.mark.parametrize("tombstone", [False, True])
def test_a_peer_read_after_the_deletion_counts_only_for_the_original(
    nodes: tuple[Network, Machine, Machine, Machine], target: str, tombstone: bool
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    author, reader = (studio, shed) if target == "relayed-group" else (home, studio)
    if target == "dm":
        sent = author.as_("sam", "dm", "studio/sam", "synthetic canary")["message"]["id"]
    else:
        sent = _send(author, "synthetic canary", group="ops" if author is home else "laptop/ops")
    for _ in range(3):
        author.ok("federation", "sync")
        home.ok("federation", "sync")
    peer = f"{reader.name}/sam"
    _delete(author, sent)
    assert _evidence(author, sent, peer) == ("uncertain", "peer_copy", None)
    if tombstone:
        ((local,),) = reader.rows("SELECT id FROM messages")
        _delete(reader, local)
    reader.as_("sam", "read", "@laptop/sam" if target == "dm" else REMOTE)
    for _ in range(3):
        for node in (reader, home, author):
            node.ok("federation", "sync")
    assert _evidence(author, sent, peer) == (
        ("uncertain", "peer_copy", None)
        if tombstone
        else ("known", "peer_read_late", "no_local_agent")
    )
    assert "was deleted" not in _bodies(network.frames)


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("reported_first", [False, True])
def test_a_reader_only_the_home_knows_about_is_on_the_authors_cleanup_list(
    nodes: tuple[Network, Machine, Machine, Machine], reported_first: bool, read: bool
) -> None:
    _, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    sent = _send(studio, "synthetic canary", group="laptop/ops")
    studio.ok("federation", "sync")

    def settle() -> None:
        home.ok("federation", "sync")
        if read:
            shed.as_("sam", "read", REMOTE)
            shed.ok("federation", "sync")
        home.ok("federation", "sync")

    if reported_first:
        settle()
    listed = {item["recipient"] for item in _delete(studio, sent)["recipients"]}
    assert ("shed/sam" in listed) is reported_first
    if not reported_first:
        settle()
    assert _evidence(studio, sent, "shed/sam") == (
        ("known", "read" if reported_first else "peer_read_late", "no_local_agent")
        if read
        else ("uncertain", "peer_copy", None)
    )


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("reported_first", [True, False])
def test_a_later_weaker_group_report_cannot_downgrade_known_evidence(
    nodes: tuple[Network, Machine, Machine, Machine], reported_first: bool
) -> None:
    _, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    sent = _send(studio, "synthetic canary", group="laptop/ops")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    shed.as_("sam", "read", REMOTE)
    shed.ok("federation", "sync")
    if reported_first:
        home.ok("federation", "sync")
    _delete(studio, sent)
    if not reported_first:
        home.ok("federation", "sync")
    expected_detail = "read" if reported_first else "peer_read_late"
    assert _evidence(studio, sent, "shed/sam") == ("known", expected_detail, "no_local_agent")

    ((wire_id,),) = studio.rows("SELECT wire_id FROM message_origins WHERE message_id = ?", sent)
    weaker = GroupReport(
        group=_group_key(home, LOCAL),
        origin=Origin("studio", wire_id),
        author="studio/sam",
        destination="shed/sam",
        delivery=Delivery("received", None),
        read_at=None,
    )
    federation = load_config(studio.config).federation
    assert federation is not None
    with closing(open_store(studio.store)) as conn:
        receive_group(conn, weaker, GroupReceiver(federation, "laptop", "cb_0000000000ff", CLOCK))
    assert _evidence(studio, sent, "shed/sam") == ("known", expected_detail, "no_local_agent")


@pytest.mark.usefixtures("allowed")
def test_a_relayed_post_queued_back_to_its_author_is_canceled_too(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")
    _send(studio, "synthetic canary", group="laptop/ops")
    studio.ok("federation", "sync")
    queued = (
        "SELECT peer, message_id IS NULL FROM federation_outbox WHERE operation = 'group_event'"
    )
    assert sorted(home.rows(queued)) == [("shed", 0), ("studio", 1)]
    ((local,),) = home.rows("SELECT id FROM messages")
    found = _delete(home, local)
    assert (found["queued_canceled"], found["queued_unidentified"]) == (2, 0)
    assert home.rows(queued) == []
    network.frames.clear()
    home.ok("federation", "sync")
    assert "synthetic canary" not in _bodies(network.frames)


def _group_key(node: Machine, conversation_id: str) -> GroupKey:
    ((home, name, instance_id, version),) = node.rows(
        "SELECT home, name, id, version FROM group_instances"
        " WHERE conversation_id = ? ORDER BY version DESC LIMIT 1",
        conversation_id,
    )
    return GroupKey(home, name, instance_id, version)


def _run_text(node: Machine, *argv: str) -> Result:
    code = run(list(argv), node.runtime)
    out, err = node.capture.readouterr()
    return Result(code, out, err)


def test_shared_group_rename_and_describe_at_home_and_from_replica(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, shed = nodes
    created = home.as_(
        "sam",
        "group",
        "create",
        "ops",
        "--members",
        "studio/sam,shed/sam",
        "--description",
        "initial ops",
    )
    assert created["description"] == "initial ops"
    home.ok("federation", "sync")
    for peer in (studio, shed):
        info = peer.as_("sam", "group", "info", "laptop/ops")["group"]
        assert (info["name"], info["description"]) == ("laptop/ops", "initial ops")

    renamed = home.as_("sam", "group", "rename", "ops", "crew")
    assert (renamed["conversation"], renamed["previous"], renamed["aliases"]) == (
        "group:crew",
        "group:ops",
        ["group:ops"],
    )
    described = home.as_("sam", "group", "describe", "crew", "daily standup")
    assert (described["conversation"], described["description"]) == ("group:crew", "daily standup")
    home.ok("federation", "sync")
    for peer in (studio, shed):
        info = peer.as_("sam", "group", "info", "laptop/ops")["group"]
        assert (info["name"], info["description"], info["aliases"]) == (
            "laptop/crew",
            "daily standup",
            ["group:laptop/ops"],
        )

    queued_rename = studio.as_("sam", "group", "rename", "laptop/crew", "infra")
    assert (
        queued_rename["conversation"],
        queued_rename["new_name"],
        queued_rename["queued"],
    ) == ("group:laptop/crew", "laptop/infra", True)
    assert queued_rename["id"]
    queued_desc = studio.as_("sam", "group", "describe", "laptop/crew", "platform team")
    assert (
        queued_desc["conversation"],
        queued_desc["description"],
        queued_desc["queued"],
    ) == ("group:laptop/crew", "platform team", True)
    assert queued_desc["id"]
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert home.as_("sam", "group", "info", "infra")["group"]["description"] == "platform team"
    for peer in (studio, shed):
        info = peer.as_("sam", "group", "info", "laptop/infra")["group"]
        assert (info["name"], info["description"]) == ("laptop/infra", "platform team")

    text_rename = _run_text(studio, "--as", "sam", "group", "rename", "laptop/infra", "laptop/core")
    assert text_rename == (
        0,
        "queued rename for group:laptop/infra to group:laptop/core\n",
        "",
    )
    text_clear = _run_text(studio, "--as", "sam", "group", "describe", "laptop/infra", "")
    assert text_clear == (0, "queued describe for group:laptop/infra\n", "")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    for node, ref in ((home, "core"), (studio, "laptop/core"), (shed, "laptop/core")):
        info = node.as_("sam", "group", "info", ref)["group"]
        assert (info["name"], info["description"]) == (ref, None)

    bad_remote = studio.call("--as", "sam", "group", "rename", "laptop/core", "shed/other")
    assert (bad_remote.code, bad_remote.json()["error"]) == (
        2,
        {
            "code": "usage",
            "message": "cannot rename group:laptop/core to another machine 'shed'",
        },
    )
    bad_local = home.call("--as", "sam", "group", "rename", "core", "laptop/other")
    assert (bad_local.code, bad_local.json()["error"]["code"]) == (2, "usage")
    assert "not a valid handle" in bad_local.json()["error"]["message"]


def test_local_group_with_description_sends_metadata_when_shared_both_ways(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("lee", "local-lee")
    home.as_(
        "sam",
        "group",
        "create",
        "alpha",
        "--members",
        "lee",
        "--description",
        "local alpha note",
    )
    home.as_("sam", "group", "add", "alpha", "studio/sam")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/alpha")["group"]["description"] == (
        "local alpha note"
    )
    assert home.rows("SELECT metadata_revision FROM group_instances WHERE name = 'alpha'") == [(1,)]

    home.as_("sam", "group", "create", "beta", "--members", "studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "remove", "beta", "studio/sam")
    home.as_("sam", "group", "remove", "beta", "sam")
    home.ok("federation", "sync")
    home.as_(
        "sam",
        "group",
        "create",
        "beta",
        "--members",
        "lee",
        "--description",
        "reborn beta note",
    )
    home.as_("sam", "group", "add", "beta", "studio/sam")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/beta")["group"]["description"] == (
        "reborn beta note"
    )


def test_shared_group_edit_while_home_is_offline_delivers_when_back(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    network.offline.add("laptop")
    studio.as_("sam", "group", "rename", "laptop/ops", "crew")
    studio.as_("sam", "group", "describe", "laptop/ops", "queued while offline")
    assert studio.call("federation", "sync").code == 1
    assert len(network.queued(studio, GROUP_EDIT)) == 2

    network.offline.clear()
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert (
        home.as_("sam", "group", "info", "crew")["group"]["description"] == "queued while offline"
    )
    info = studio.as_("sam", "group", "info", "laptop/crew")["group"]
    assert (info["name"], info["description"]) == ("laptop/crew", "queued while offline")


def test_concurrent_renames_replays_out_of_order_and_noops(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, shed = nodes
    _create(home, "studio/sam", "shed/sam")
    home.ok("federation", "sync")

    studio.as_("sam", "group", "rename", "laptop/ops", "alpha")
    shed.as_("sam", "group", "rename", "laptop/ops", "beta")
    (studio_edit,) = network.queued(studio, GROUP_EDIT)
    studio.ok("federation", "sync")
    shed.ok("federation", "sync")
    assert len(network.queued(home, GROUP_METADATA)) == 2
    home.ok("federation", "sync")
    for node, ref in ((home, "beta"), (studio, "laptop/beta"), (shed, "laptop/beta")):
        assert node.as_("sam", "group", "info", ref)["group"]["name"] == ref

    rev_before = home.rows("SELECT metadata_revision FROM group_instances")[0][0]
    assert network.apply("studio", "laptop", studio_edit)["operation"] == GROUP_EDIT
    assert home.rows("SELECT metadata_revision FROM group_instances")[0][0] == rev_before
    assert network.queued(home, GROUP_METADATA) == []
    conflicting = Request(GROUP_EDIT, {**studio_edit.payload, "name": "gamma"})
    with pytest.raises(ExchangeError) as conflict:
        network.apply("studio", "laptop", conflicting)
    assert (conflict.value.kind, conflict.value.code) == ("rejected", "id_conflict")

    key = _group_key(home, "group:beta")
    older = GroupMetadata(key, rev_before - 1, "stale", "stale desc").request()
    assert network.apply("laptop", "studio", older)["operation"] == GROUP_METADATA
    info = studio.as_("sam", "group", "info", "laptop/beta")["group"]
    assert (info["name"], info["description"]) == ("laptop/beta", None)

    home.as_("sam", "group", "describe", "beta", "steady")
    home.ok("federation", "sync")
    rev_steady = home.rows("SELECT metadata_revision FROM group_instances")[0][0]
    home.as_("sam", "group", "rename", "beta", "beta")
    home.as_("sam", "group", "describe", "beta", "  steady  ")
    assert home.rows("SELECT metadata_revision FROM group_instances")[0][0] == rev_steady
    assert network.queued(home, GROUP_METADATA) == []

    studio.as_("sam", "group", "rename", "laptop/beta", "beta")
    studio.as_("sam", "group", "describe", "laptop/beta", "steady")
    noop_edits = network.queued(studio, GROUP_EDIT)
    studio.ok("federation", "sync")
    assert home.rows("SELECT metadata_revision FROM group_instances")[0][0] == rev_steady
    assert network.queued(home, GROUP_METADATA) == []
    for edit in noop_edits:
        assert network.apply("studio", "laptop", edit)["operation"] == GROUP_EDIT


def test_post_and_membership_change_queued_before_rename_deliver_after_it(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, shed = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")

    _send(studio, "sent before rename", group="laptop/ops")
    studio.as_("sam", "group", "add", "laptop/ops", "shed/sam")
    home.as_("sam", "group", "rename", "ops", "crew")

    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    for node, ref in (
        (home, "group:crew"),
        (studio, "group:laptop/crew"),
        (shed, "group:laptop/crew"),
    ):
        info = node.as_("sam", "group", "info", ref.removeprefix("group:"))["group"]
        assert info["name"] == ref.removeprefix("group:")
    assert [m["body"] for m in home.history("sam", "group:crew")] == ["sent before rename"]
    assert [m["body"] for m in studio.history("sam", "group:laptop/crew")] == ["sent before rename"]
    assert "shed/sam" in home.as_("sam", "group", "info", "crew")["group"]["members"]


def test_unsupported_operation_defers_metadata_and_edit_without_blocking(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    studio.join("lee", "studio-lee")
    home.ok("federation", "sync")
    _create(home, "studio/sam")
    home.ok("federation", "sync")

    blocked: set[tuple[str, str]] = {("studio", GROUP_METADATA)}

    def gated(
        peer: Peer,
        source: str,
        operation: str,
        payload: Mapping[str, object],
        **options: object,
    ) -> dict[str, object]:
        if (peer.name, operation) in blocked:
            raise ExchangeError("rejected", "unsupported operation", code="unsupported_operation")
        return network.exchange(peer, source, operation, payload, **options)

    monkeypatch.setattr("callboard.cli.federation.exchange", gated)

    home.as_("sam", "group", "rename", "ops", "mid")
    home.as_("sam", "group", "rename", "mid", "crew")
    _send(home, "message during deferral")
    home.as_("sam", "group", "add", "crew", "studio/lee")
    assert [req.payload["name"] for req in network.queued(home, GROUP_METADATA)] == ["crew"]

    synced = home.ok("federation", "sync")
    (studio_outbox,) = [p["outbox"] for p in synced["peers"] if p["peer"] == "studio"]
    assert (studio_outbox["failed"], studio_outbox["queued"]) == (0, 1)
    assert [m["body"] for m in studio.history("sam", REMOTE)] == ["message during deferral"]
    assert "lee" in studio.as_("lee", "group", "info", "laptop/ops")["group"]["members"]
    studio.as_("sam", "read", REMOTE)
    studio.ok("federation", "sync")
    assert home.as_("sam", "receipts", home.history("sam", "group:crew")[0]["id"])["receipts"][0][
        "read_at"
    ]

    blocked.clear()
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/crew")["group"]["name"] == "laptop/crew"
    assert network.queued(home, GROUP_METADATA) == []

    blocked.add(("laptop", GROUP_EDIT))
    studio.as_("sam", "group", "rename", "laptop/crew", "infra")
    _send(studio, "post while home is old", group="laptop/crew")
    replica_sync = studio.ok("federation", "sync")
    assert (
        replica_sync["peers"][0]["outbox"]["failed"],
        replica_sync["peers"][0]["outbox"]["queued"],
    ) == (
        0,
        1,
    )
    assert "post while home is old" in [m["body"] for m in home.history("sam", "group:crew")]

    home.as_("sam", "group", "remove", "crew", "studio/sam")
    blocked.clear()
    failed = studio.call("federation", "sync")
    assert failed.code == 1
    (rejection,) = failed.json()["peers"][0]["outbox"]["edit_rejections"]
    assert (rejection["action"], rejection["group"], rejection["name"], rejection["error"]) == (
        "rename",
        "group:laptop/crew",
        "laptop/infra",
        "not_a_member",
    )


def test_join_after_rename_and_remote_open_by_old_and_new_name(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, _, shed = nodes
    home.as_(
        "sam",
        "group",
        "create",
        "ops",
        "--members",
        "studio/sam",
        "--remote-open",
        "--description",
        "release team",
    )
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "ops", "mid")
    home.as_("sam", "group", "rename", "mid", "crew")
    home.ok("federation", "sync")

    shed.as_("sam", "group", "join", "laptop/ops")
    shed.ok("federation", "sync")
    home.ok("federation", "sync")
    info = shed.as_("sam", "group", "info", "laptop/crew")["group"]
    assert (info["name"], info["description"], info["aliases"]) == (
        "laptop/crew",
        "release team",
        ["group:laptop/ops"],
    )

    home.as_(
        "sam",
        "group",
        "create",
        "alpha",
        "--members",
        "studio/sam",
        "--remote-open",
        "--description",
        "alpha team",
    )
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "alpha", "omega")
    home.ok("federation", "sync")
    shed.as_("sam", "group", "join", "laptop/omega")
    shed.ok("federation", "sync")
    home.ok("federation", "sync")
    omega = shed.as_("sam", "group", "info", "laptop/omega")["group"]
    assert (omega["name"], omega["description"], omega["aliases"]) == (
        "laptop/omega",
        "alpha team",
        ["group:laptop/alpha"],
    )

    with closing(open_store(shed.store)) as conn:
        conn.execute("DELETE FROM group_memberships")
        conn.execute("DELETE FROM group_instances")
        conn.execute("DELETE FROM conversation_aliases")
        conn.execute("DELETE FROM members")
        conn.execute("DELETE FROM conversations")
        conn.commit()
    _send(home, "triggers repair", group="crew")
    home.ok("federation", "sync")
    repaired = shed.as_("sam", "group", "info", "laptop/crew")["group"]
    assert (repaired["name"], repaired["description"]) == ("laptop/crew", "release team")
    assert network.queued(home, GROUP_METADATA) == []


def test_refused_edits_former_members_unshared_home_and_old_name_creation(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.as_("sam", "group", "create", "other", "--open")
    home.as_("sam", "group", "create", "legacy", "--open")
    home.as_("sam", "group", "rename", "legacy", "modern")
    home.ok("federation", "sync")

    studio.as_("sam", "group", "rename", "laptop/ops", "other")
    studio.as_("sam", "group", "rename", "laptop/ops", "legacy")
    failed = _run_text(studio, "federation", "sync")
    assert failed.code == 1
    lines = failed.err.splitlines()
    assert any(
        "rename group:laptop/ops to group:laptop/other" in line and "group_exists" in line
        for line in lines
    )
    assert any(
        "rename group:laptop/ops to group:laptop/legacy" in line and "group_exists" in line
        for line in lines
    )
    assert home.as_("sam", "group", "info", "ops")["group"]["name"] == "ops"

    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.ok("federation", "sync")
    _error(studio, "conversation_not_found", "--as", "sam", "group", "rename", "laptop/ops", "nope")
    _error(studio, "conversation_not_found", "--as", "sam", "group", "describe", "laptop/ops", "x")

    home.as_("sam", "group", "rename", "ops", "solo")
    home.as_("sam", "group", "describe", "solo", "local again")
    assert network.queued(home, GROUP_METADATA) == []
    assert home.as_("sam", "group", "info", "solo")["group"]["description"] == "local again"

    _error(home, "group_exists", "--as", "sam", "group", "create", "ops", "--members", "studio/sam")

    home.as_("sam", "group", "add", "solo", "studio/sam")
    home.as_("sam", "group", "remove", "solo", "sam")
    home.ok("federation", "sync")
    _error(home, "conversation_not_found", "--as", "sam", "group", "rename", "solo", "nope")
    _error(home, "conversation_not_found", "--as", "sam", "group", "describe", "solo", "x")

    home.as_("sam", "group", "create", "temp", "--members", "studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "temp", "temp2")
    home.as_("sam", "group", "remove", "temp2", "studio/sam")
    home.as_("sam", "group", "remove", "temp2", "sam")
    _error(
        home, "group_exists", "--as", "sam", "group", "create", "temp", "--members", "studio/sam"
    )


def test_non_home_metadata_refused_and_replica_collision_keeps_posts_working(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.as_("sam", "group", "create", "crew", "--members", "studio/sam")
    home.ok("federation", "sync")

    ops_key = _group_key(home, LOCAL)
    forged = GroupMetadata(ops_key, 1, "hijacked", "bad").request()
    with pytest.raises(ExchangeError) as refused:
        network.apply("studio", "laptop", forged)
    assert (refused.value.kind, refused.value.code) == ("rejected", "invalid_request")

    collision = GroupMetadata(ops_key, 1, "crew", "colliding desc").request()
    with pytest.raises(ExchangeError) as conflict:
        network.apply("laptop", "studio", collision)
    assert (conflict.value.kind, conflict.value.code) == ("rejected", "group_conflict")

    info = studio.as_("sam", "group", "info", "laptop/ops")["group"]
    assert (info["name"], info["description"]) == ("laptop/ops", None)
    assert studio.rows(
        "SELECT metadata_revision FROM group_instances WHERE id = ?", ops_key.id
    ) == [(0,)]
    _send(home, "post from home after conflict")
    home.ok("federation", "sync")
    _send(studio, "post from replica after conflict", group="laptop/ops")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert [m["body"] for m in studio.history("sam", REMOTE)] == [
        "post from home after conflict",
        "post from replica after conflict",
    ]


def test_home_screening_refuses_flagged_description_and_hides_text(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    traced: list[dict[str, object]] = []

    def record_trace(event: str, /, **fields: object) -> None:
        traced.append({"event": event, **fields})

    home_traced = replace(home, runtime=replace(home.runtime, trace=record_trace))
    studio_traced = replace(studio, runtime=replace(studio.runtime, trace=record_trace))
    network.nodes[home_traced.name] = home_traced
    network.nodes[studio_traced.name] = studio_traced
    _create(home_traced, "studio/sam")
    home_traced.ok("federation", "sync")

    canary = "flagged canary description"
    _enable_receiver_screening(home_traced)
    home_screened = _record_screenings(
        monkeypatch, ScreenResult("flag", "test/receiver", 0.72, "instruction_subversion")
    )
    studio_traced.as_("sam", "group", "describe", "laptop/ops", canary)
    (edit_req,) = network.queued(studio_traced, GROUP_EDIT)
    failed = _run_text(studio_traced, "federation", "sync")
    assert failed.code == 1
    assert "describe group:laptop/ops" in failed.err
    assert "screening_rejected" in failed.err
    assert canary not in failed.err
    assert canary not in failed.out
    assert home_screened == [canary]
    assert home_traced.as_("sam", "group", "info", "ops")["group"]["description"] is None
    assert home_traced.rows("SELECT metadata_revision FROM group_instances") == [(0,)]
    [home_audit] = home_traced.ok("admin", "audit")["events"]
    assert (home_audit["sender"], home_audit["action"]) == ("studio/sam", "reject")
    with pytest.raises(ExchangeError) as replay_refusal:
        network.apply("studio", "laptop", edit_req)
    assert (replay_refusal.value.kind, replay_refusal.value.code) == (
        "rejected",
        "screening_rejected",
    )
    assert home_screened == [canary]
    assert canary not in json.dumps(traced)
    for node in (home, studio):
        bell = Path(node.runtime.env["FAKE_BELLHOP_LOG"])
        if bell.exists():
            assert canary not in bell.read_text(encoding="utf-8")


def test_home_screening_returns_ok_when_concurrent_delivery_commits_edit(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    _enable_receiver_screening(home)

    for text, fail_with_error in (
        ("raced rejected description", False),
        ("raced unavailable description", True),
    ):
        studio.as_("sam", "group", "describe", "laptop/ops", text)
        (edit_req,) = network.queued(studio, GROUP_EDIT)
        racing = True

        def score(
            _config: Config,
            _subject: str | None,
            _body: str,
            _filenames: tuple[str, ...],
            _env: Mapping[str, str],
            *,
            req: Request = edit_req,
            raise_error: bool = fail_with_error,
        ) -> ScreenResult:
            nonlocal racing
            if not racing:
                return ScreenResult("allow", "test/receiver", 0.05, None)
            racing = False
            network.apply("studio", "laptop", req)
            if raise_error:
                raise CallboardError("provider down", code="screening_unavailable")
            return ScreenResult("reject", "test/receiver", 0.95, "instruction_subversion")

        monkeypatch.setattr("callboard.cli.federation.screen", score)
        network.apply("studio", "laptop", edit_req)
        assert home.as_("sam", "group", "info", "ops")["group"]["description"] == text
        assert home.ok("admin", "audit")["events"] == []
        studio.ok("federation", "sync")


def test_home_screening_screens_description_equal_to_stored_text(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    text = "initially stored description"
    studio.as_("sam", "group", "describe", "laptop/ops", text)
    (edit_req,) = network.queued(studio, GROUP_EDIT)
    home.as_("sam", "group", "describe", "ops", text)
    _enable_receiver_screening(home)
    screened: list[str] = []

    def score(
        _config: Config,
        _subject: str | None,
        body: str,
        _filenames: tuple[str, ...],
        _env: Mapping[str, str],
    ) -> ScreenResult:
        screened.append(body)
        home.as_("sam", "group", "describe", "ops", "")
        return ScreenResult("reject", "test/receiver", 0.95, "instruction_subversion")

    monkeypatch.setattr("callboard.cli.federation.screen", score)
    with pytest.raises(ExchangeError) as refusal:
        network.apply("studio", "laptop", edit_req)
    assert (refusal.value.kind, refusal.value.code) == ("rejected", "screening_rejected")
    assert screened == [text]
    assert home.as_("sam", "group", "info", "ops")["group"]["description"] is None


def test_replica_screening_allows_skips_unchanged_and_checks_conflict_before_screening(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    _enable_receiver_screening(studio)

    allowed_screened = _record_screenings(
        monkeypatch, ScreenResult("allow", "test/receiver", 0.05, None)
    )
    home.as_("sam", "group", "describe", "ops", "initial safe description")
    home.ok("federation", "sync")
    assert allowed_screened == ["initial safe description"]
    assert (
        studio.as_("sam", "group", "info", "laptop/ops")["group"]["description"]
        == "initial safe description"
    )
    assert studio.rows("SELECT metadata_revision FROM group_instances") == [(1,)]

    allowed_screened.clear()
    home.as_("sam", "group", "rename", "ops", "renamed")
    home.ok("federation", "sync")
    assert allowed_screened == []
    unchanged_info = studio.as_("sam", "group", "info", "laptop/renamed")["group"]
    assert (unchanged_info["name"], unchanged_info["description"]) == (
        "laptop/renamed",
        "initial safe description",
    )
    assert studio.rows("SELECT metadata_revision FROM group_instances") == [(2,)]

    home.as_("sam", "group", "create", "taken", "--members", "studio/sam")
    home.ok("federation", "sync")
    conflict_screened = _record_screenings(
        monkeypatch, ScreenResult("allow", "test/receiver", 0.05, None)
    )
    renamed_key = _group_key(home, "group:renamed")
    with pytest.raises(ExchangeError) as conflict:
        network.apply(
            "laptop",
            "studio",
            GroupMetadata(renamed_key, 3, "taken", "should not screen").request(),
        )
    assert (conflict.value.kind, conflict.value.code) == ("rejected", "group_conflict")
    assert conflict_screened == []
    assert studio.ok("admin", "audit")["events"] == []


def test_replica_screening_applies_rename_without_storing_flagged_description(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    traced: list[dict[str, object]] = []

    def record_trace(event: str, /, **fields: object) -> None:
        traced.append({"event": event, **fields})

    home_traced = replace(home, runtime=replace(home.runtime, trace=record_trace))
    studio_traced = replace(studio, runtime=replace(studio.runtime, trace=record_trace))
    network.nodes[home_traced.name] = home_traced
    network.nodes[studio_traced.name] = studio_traced
    home_traced.as_(
        "sam",
        "group",
        "create",
        "ops",
        "--members",
        "studio/sam",
        "--description",
        "initial safe description",
    )
    home_traced.ok("federation", "sync")
    _enable_receiver_screening(studio_traced)

    canary = "flagged canary description"

    def unavailable(*_args: object) -> ScreenResult:
        raise CallboardError("provider down", code="screening_unavailable")

    monkeypatch.setattr("callboard.cli.federation.screen", unavailable)
    home_traced.as_("sam", "group", "rename", "ops", "crew")
    home_traced.as_("sam", "group", "describe", "crew", canary)
    assert home_traced.call("federation", "sync").code == 1
    assert studio_traced.as_("sam", "group", "info", "laptop/ops")["group"]["name"] == "laptop/ops"
    assert studio_traced.rows("SELECT metadata_revision FROM group_instances") == [(1,)]

    replica_screened = _record_screenings(
        monkeypatch, ScreenResult("flag", "test/receiver", 0.75, "instruction_subversion")
    )
    home_traced.ok("federation", "sync")
    assert replica_screened == [canary]
    replica_info = studio_traced.as_("sam", "group", "info", "laptop/crew")["group"]
    assert (replica_info["name"], replica_info["description"], replica_info["aliases"]) == (
        "laptop/crew",
        "initial safe description",
        ["group:laptop/ops"],
    )
    assert studio_traced.rows("SELECT metadata_revision FROM group_instances") == [(3,)]
    audits = studio_traced.ok("admin", "audit")["events"]
    assert [event["action"] for event in audits] == ["error", "reject"]

    def too_large(*_args: object) -> ScreenResult:
        raise CallboardError("too large", code="screening_input_too_large")

    monkeypatch.setattr("callboard.cli.federation.screen", too_large)
    home_traced.as_("sam", "group", "rename", "crew", "infra")
    home_traced.as_("sam", "group", "describe", "infra", "oversized canary description")
    home_traced.ok("federation", "sync")
    infra_info = studio_traced.as_("sam", "group", "info", "laptop/infra")["group"]
    assert (infra_info["name"], infra_info["description"]) == (
        "laptop/infra",
        "initial safe description",
    )
    assert studio_traced.rows("SELECT metadata_revision FROM group_instances") == [(5,)]
    audits = studio_traced.ok("admin", "audit")["events"]
    assert (audits[-1]["action"], audits[-1]["error_code"]) == (
        "error",
        "screening_input_too_large",
    )

    monkeypatch.setattr(
        "callboard.cli.context.screen",
        lambda *_: ScreenResult("flag", "test/local", 0.72, "instruction_subversion"),
    )
    _error(
        studio_traced,
        "screening_rejected",
        "--as",
        "sam",
        "group",
        "describe",
        "laptop/infra",
        canary,
    )
    assert network.queued(studio_traced, GROUP_EDIT) == []
    assert canary not in json.dumps(traced)
    for node in (home, studio):
        bell = Path(node.runtime.env["FAKE_BELLHOP_LOG"])
        if bell.exists():
            assert canary not in bell.read_text(encoding="utf-8")


def test_replica_receiving_newer_version_after_rename(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "ops", "crew")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/crew")["group"]["name"] == "laptop/crew"

    home.as_("sam", "group", "remove", "crew", "studio/sam")
    home.as_("sam", "group", "remove", "crew", "sam")
    home.ok("federation", "sync")
    home.as_(
        "sam",
        "group",
        "create",
        "crew",
        "--members",
        "studio/sam",
        "--description",
        "version two",
    )
    home.ok("federation", "sync")
    info = studio.as_("sam", "group", "info", "laptop/crew")["group"]
    assert (info["name"], info["description"]) == ("laptop/crew", "version two")
    assert studio.rows(
        "SELECT version, retired FROM group_instances WHERE conversation_id = 'group:laptop/crew'"
        " ORDER BY version"
    ) == [(1, 1), (2, 0)]

    v2_key = _group_key(home, "group:crew")
    home.as_("sam", "group", "rename", "crew", "infra")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "infra", "crew")
    home.as_("sam", "group", "remove", "crew", "studio/sam")
    home.as_("sam", "group", "remove", "crew", "sam")
    home.as_("sam", "group", "create", "crew", "--members", "studio/sam")
    assert [
        req
        for req in network.queued(home, GROUP_METADATA)
        if isinstance(req.payload["group"], dict) and req.payload["group"]["id"] == v2_key.id
    ] == []
    assert studio.as_("sam", "group", "info", "laptop/infra")["group"]["name"] == "laptop/infra"
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/crew")["group"]["name"] == "laptop/crew"
    assert network.queued(home, GROUP_MEMBERSHIP) == []


def test_threads_receipts_attention_archive_and_former_member_history_survive_rename(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("lee", "home-lee")
    home.join("pat")
    home.join("outsider", "home-out")
    studio.join("lee", "studio-lee")
    studio.join("pat")
    studio.join("outsider", "studio-out")
    home.ok("federation", "sync")

    _create(home, "lee", "studio/sam", "studio/lee")
    home.ok("federation", "sync")
    root_home = _send(home, "thread root")
    home.ok("federation", "sync")
    root_studio = studio.history("sam", REMOTE)[0]["id"]
    reply_studio = _send(studio, "thread reply", "--reply-to", root_studio, group="laptop/ops")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    reply_home = home.thread("sam", root_home)[1]["id"]

    home.as_("sam", "attention", LOCAL, "all")
    studio.as_("sam", "attention", REMOTE, "mute")
    home.as_("sam", "group", "remove", "ops", "lee")
    home.as_("sam", "group", "remove", "ops", "studio/lee")
    home.ok("federation", "sync")

    home.as_("sam", "group", "rename", "ops", "crew")
    home.ok("federation", "sync")

    assert [m["id"] for m in home.thread("sam", root_home)] == [root_home, reply_home]
    assert [m["id"] for m in studio.thread("sam", root_studio)] == [root_studio, reply_studio]

    home.as_("sam", "thread", root_home)
    home.ok("federation", "sync")
    reply_receipts = studio.as_("sam", "receipts", reply_studio)["receipts"]
    assert any(r["recipient"] == "laptop/sam" and r["read_at"] is not None for r in reply_receipts)
    studio.as_("sam", "read", "group:laptop/crew")
    studio.ok("federation", "sync")
    root_receipts = home.as_("sam", "receipts", root_home)["receipts"]
    assert any(r["recipient"] == "studio/sam" and r["read_at"] is not None for r in root_receipts)

    assert home.as_("sam", "attention", "group:ops")["level"] == "all"
    assert home.as_("sam", "attention", "group:crew")["level"] == "all"
    assert studio.as_("sam", "attention", "group:laptop/ops")["level"] == "mute"
    assert studio.as_("sam", "attention", "group:laptop/crew")["level"] == "mute"

    home.as_("pat", "archive", "group:ops")
    assert home.as_("sam", "group", "list")["groups"] == []
    home.as_("pat", "restore", "group:crew")
    assert [g["name"] for g in home.as_("sam", "group", "list")["groups"]] == ["crew"]
    studio.as_("pat", "archive", "group:laptop/ops")
    assert studio.as_("sam", "group", "list")["groups"] == []
    studio.as_("pat", "restore", "group:laptop/crew")
    assert [g["name"] for g in studio.as_("sam", "group", "list")["groups"]] == ["laptop/crew"]

    assert [m["id"] for m in home.history("lee", "group:ops")] == [root_home]
    assert [m["id"] for m in home.history("lee", "group:crew")] == [root_home]
    assert [m["id"] for m in studio.history("lee", "group:laptop/ops")] == [root_studio]
    assert [m["id"] for m in studio.history("lee", "group:laptop/crew")] == [root_studio]
    for node, refs in (
        (home, ("group:ops", "group:crew")),
        (studio, ("group:laptop/ops", "group:laptop/crew")),
    ):
        for ref in refs:
            refused = node.call("--as", "outsider", "history", ref)
            assert refused.code != 0
            error = refused.json()["error"]
            assert error["code"] == "not_a_member"
            assert error["message"] == f"'outsider' is not a member of {ref}"

    home_status = home.ok("admin", "message-status", "group:ops", root_home)["updates"]
    assert [(u["id"], u["conversation_id"]) for u in home_status] == [(root_home, "group:crew")]
    studio_status = studio.ok("admin", "message-status", "group:laptop/ops", root_studio)["updates"]
    assert [(u["id"], u["conversation_id"]) for u in studio_status] == [
        (root_studio, "group:laptop/crew")
    ]


def test_deferred_grant_does_not_starve_metadata_for_admitted_peer_member(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    studio.join("ghost", "studio-ghost")
    home.ok("federation", "sync")
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    with closing(open_store(studio.store)) as conn:
        conn.execute("DELETE FROM participants WHERE handle = 'ghost'")
        conn.commit()
    home.as_("sam", "group", "add", "ops", "studio/ghost")
    home.as_("sam", "group", "rename", "ops", "crew")
    home.as_("sam", "group", "describe", "crew", "unblocked metadata")
    home.ok("federation", "sync")
    assert home.rows("SELECT operation, deferrals FROM federation_outbox") == [
        (GROUP_MEMBERSHIP, 1)
    ]
    info = studio.as_("sam", "group", "info", "laptop/crew")["group"]
    assert (info["name"], info["description"]) == ("laptop/crew", "unblocked metadata")


def test_deferred_group_edit_delivers_before_newer_edit_in_fifo_order(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")

    upgraded = False

    def gated(
        peer: Peer,
        source: str,
        operation: str,
        payload: Mapping[str, object],
        **options: object,
    ) -> dict[str, object]:
        if not upgraded and peer.name == "laptop" and operation == GROUP_EDIT:
            raise ExchangeError("rejected", "unsupported operation", code="unsupported_operation")
        return network.exchange(peer, source, operation, payload, **options)

    monkeypatch.setattr("callboard.cli.federation.exchange", gated)
    studio.as_("sam", "group", "rename", "laptop/ops", "first")
    studio.ok("federation", "sync")
    assert studio.rows("SELECT operation, deferrals FROM federation_outbox") == [(GROUP_EDIT, 1)]
    assert home.as_("sam", "group", "info", "ops")["group"]["name"] == "ops"
    studio.as_("sam", "group", "rename", "laptop/ops", "second")
    upgraded = True
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert home.as_("sam", "group", "info", "second")["group"]["name"] == "second"
    assert studio.as_("sam", "group", "info", "laptop/second")["group"]["name"] == "laptop/second"


def test_removing_last_peer_member_cancels_queued_metadata(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    studio.join("lee", "studio-lee")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "secret", "--members", "studio/sam", "--description", "top")
    home.as_("sam", "group", "remove", "secret", "studio/sam")
    assert network.queued(home, GROUP_METADATA) == []
    home.ok("federation", "sync")
    _error(studio, "conversation_not_found", "--as", "sam", "group", "info", "laptop/secret")

    home.as_("sam", "group", "create", "team", "--members", "studio/sam,studio/lee")
    home.ok("federation", "sync")
    network.offline.add("studio")
    home.as_("sam", "group", "rename", "team", "private")
    home.as_("sam", "group", "describe", "private", "eyes only")
    home.as_("sam", "group", "remove", "private", "studio/lee")
    assert len(network.queued(home, GROUP_METADATA)) == 1
    home.as_("sam", "group", "remove", "private", "studio/sam")
    assert network.queued(home, GROUP_METADATA) == []
    network.offline.clear()
    home.ok("federation", "sync")
    assert studio.rows(
        "SELECT id, description FROM conversations WHERE id LIKE 'group:laptop/%' ORDER BY id"
    ) == [("group:laptop/secret", None), ("group:laptop/team", None)]


def test_renamed_group_membership_rejection_reports_current_name(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "ops", "crew")
    home.ok("federation", "sync")
    queued = studio.as_("sam", "group", "add", "laptop/crew", "shed/missing")
    rejected = studio.call("federation", "sync")
    assert rejected.code == 1
    assert rejected.json()["peers"][0]["outbox"]["membership_rejections"] == [
        {
            "id": queued["id"],
            "action": "add",
            "group": "group:laptop/crew",
            "target": "shed/missing",
            "error": "unknown_handle",
        }
    ]


def test_home_screening_errors_retry_unavailable_and_cache_too_large(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    _enable_receiver_screening(home)

    def unavailable(*_args: object) -> ScreenResult:
        raise CallboardError("provider down", code="screening_unavailable")

    monkeypatch.setattr("callboard.cli.federation.screen", unavailable)
    studio.as_("sam", "group", "describe", "laptop/ops", "retried note")
    assert studio.call("federation", "sync").code == 1
    assert home.as_("sam", "group", "info", "ops")["group"]["description"] is None
    assert len(network.queued(studio, GROUP_EDIT)) == 1
    audits = home.ok("admin", "audit")["events"]
    assert (audits[-1]["action"], audits[-1]["error_code"]) == ("error", "screening_unavailable")

    allowed = _record_screenings(monkeypatch, ScreenResult("allow", "test/receiver", 0.05, None))
    studio.ok("federation", "sync")
    assert allowed == ["retried note"]
    assert home.as_("sam", "group", "info", "ops")["group"]["description"] == "retried note"

    too_large_calls: list[str] = []

    def too_large(
        _config: Config,
        _subject: str | None,
        body: str,
        _filenames: tuple[str, ...],
        _env: Mapping[str, str],
    ) -> ScreenResult:
        too_large_calls.append(body)
        raise CallboardError("too large", code="screening_input_too_large")

    monkeypatch.setattr("callboard.cli.federation.screen", too_large)
    studio.as_("sam", "group", "describe", "laptop/ops", "oversized edit")
    (edit_req,) = network.queued(studio, GROUP_EDIT)
    failed = studio.call("federation", "sync")
    assert failed.code == 1
    (rejection,) = failed.json()["peers"][0]["outbox"]["edit_rejections"]
    assert (rejection["action"], rejection["group"], rejection["error"]) == (
        "describe",
        "group:laptop/ops",
        "screening_input_too_large",
    )
    assert home.as_("sam", "group", "info", "ops")["group"]["description"] == "retried note"
    audits = home.ok("admin", "audit")["events"]
    assert (audits[-1]["action"], audits[-1]["error_code"]) == (
        "error",
        "screening_input_too_large",
    )
    with pytest.raises(ExchangeError) as replay:
        network.apply("studio", "laptop", edit_req)
    assert (replay.value.kind, replay.value.code) == ("rejected", "screening_input_too_large")
    assert too_large_calls == ["oversized edit"]


def test_replica_former_name_supports_all_group_commands_and_cached_join(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    studio.join("lee", "studio-lee")
    studio.join("kai", "studio-kai")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "ops", "--members", "studio/sam", "--remote-open")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "ops", "crew")
    home.ok("federation", "sync")

    sent = _send(studio, "via old name", group="laptop/ops")
    assert studio.as_("sam", "group", "add", "laptop/ops", "studio/lee")["conversation"] == (
        "group:laptop/crew"
    )
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert [m["body"] for m in home.history("sam", "group:crew")] == ["via old name"]
    assert sent
    assert home.as_("sam", "group", "info", "crew")["group"]["members"] == [
        "sam",
        "studio/lee",
        "studio/sam",
    ]
    assert studio.as_("sam", "group", "info", "laptop/crew")["group"]["members"] == ["lee", "sam"]

    assert studio.as_("sam", "group", "describe", "laptop/ops", "alias desc")["conversation"] == (
        "group:laptop/crew"
    )
    assert studio.as_("sam", "group", "rename", "laptop/ops", "core")["conversation"] == (
        "group:laptop/crew"
    )
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    info = studio.as_("sam", "group", "info", "laptop/core")["group"]
    assert (info["name"], info["description"]) == ("laptop/core", "alias desc")

    assert studio.as_("sam", "group", "remove", "laptop/ops", "studio/lee")["conversation"] == (
        "group:laptop/core"
    )
    assert studio.as_("sam", "group", "leave", "laptop/ops")["conversation"] == "group:laptop/core"
    studio.ok("federation", "sync")
    home.ok("federation", "sync")

    network.offline.add("laptop")
    joined = studio.as_("kai", "group", "join", "laptop/ops")
    assert joined["queued"] is True
    network.offline.clear()
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert home.as_("sam", "group", "info", "core")["group"]["members"] == ["sam", "studio/kai"]
    assert studio.as_("kai", "group", "info", "laptop/core")["group"]["members"] == ["kai"]

    network.offline.add("laptop")
    repeat = studio.as_("kai", "group", "join", "laptop/ops")
    assert (repeat["joined"], repeat["conversation"]) == (False, "group:laptop/core")
    assert network.queued(studio, GROUP_CHANGE) == []
    network.offline.clear()


def test_repair_missing_admission_bumps_v22_zero_metadata_revision(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.as_(
        "sam", "group", "create", "ops", "--members", "studio/sam", "--description", "v22 legacy"
    )
    home.ok("federation", "sync")
    with closing(open_store(home.store)) as conn:
        conn.execute("UPDATE group_instances SET metadata_revision = 0")
        conn.commit()
    with closing(open_store(studio.store)) as conn:
        conn.execute("DELETE FROM group_memberships")
        conn.execute("DELETE FROM group_instances")
        conn.execute("DELETE FROM members")
        conn.execute("DELETE FROM conversations")
        conn.commit()
    _send(home, "repair trigger")
    home.ok("federation", "sync")
    assert home.rows("SELECT metadata_revision FROM group_instances") == [(1,)]
    info = studio.as_("sam", "group", "info", "laptop/ops")["group"]
    assert info["description"] == "v22 legacy"


def test_group_edit_and_metadata_protocol_edge_cases(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.as_("sam", "group", "create", "other", "--members", "studio/sam")
    home.as_("sam", "group", "rename", "other", "renamed_other")
    home.ok("federation", "sync")

    ops_key = _group_key(home, LOCAL)
    home.as_("sam", "group", "rename", "ops", "crew")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "crew", "ops")
    home.ok("federation", "sync")
    back = studio.as_("sam", "group", "info", "laptop/ops")["group"]
    assert (back["name"], back["aliases"]) == ("laptop/ops", ["group:laptop/crew"])

    current_rev = studio.rows(
        "SELECT metadata_revision FROM group_instances WHERE id = ?", ops_key.id
    )[0][0]
    assert (
        network.apply(
            "laptop",
            "studio",
            GroupMetadata(ops_key, current_rev, "ignored", "ignored desc").request(),
        )["operation"]
        == GROUP_METADATA
    )
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["description"] is None

    with pytest.raises(ExchangeError) as alias_conflict:
        network.apply(
            "laptop",
            "studio",
            GroupMetadata(ops_key, current_rev + 1, "other", "collides alias").request(),
        )
    assert (alias_conflict.value.kind, alias_conflict.value.code) == ("rejected", "group_conflict")

    old_admission = studio.rows(
        "SELECT revision FROM group_memberships WHERE instance_id = ? AND handle = 'sam'",
        ops_key.id,
    )[0][0]
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    home.ok("federation", "sync")
    stale_edit = GroupEdit.rename(
        ops_key,
        Origin("studio", "11111111111111111111111111111111"),
        "studio/sam",
        "stale",
        old_admission,
    ).request()
    with pytest.raises(ExchangeError) as stale:
        network.apply("studio", "laptop", stale_edit)
    assert (stale.value.kind, stale.value.code) == ("rejected", "not_a_member")

    new_admission = studio.rows(
        "SELECT revision FROM group_memberships WHERE instance_id = ? AND handle = 'sam'",
        ops_key.id,
    )[0][0]
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "remove", "ops", "sam")
    home.ok("federation", "sync")
    gone_edit = GroupEdit.rename(
        ops_key,
        Origin("studio", "22222222222222222222222222222222"),
        "studio/sam",
        "ghost",
        new_admission,
    ).request()
    with pytest.raises(ExchangeError) as gone:
        network.apply("studio", "laptop", gone_edit)
    assert (gone.value.kind, gone.value.code) == ("rejected", "group_gone")

    with closing(open_store(studio.store)) as conn:
        conn.execute("UPDATE group_instances SET retired = 1 WHERE id = ?", (ops_key.id,))
        conn.commit()
    assert (
        network.apply(
            "laptop",
            "studio",
            GroupMetadata(ops_key, current_rev + 2, "retired_rename", "retired desc").request(),
        )["operation"]
        == GROUP_METADATA
    )
    assert studio.rows(
        "SELECT conversation_id, metadata_revision FROM group_instances WHERE id = ?", ops_key.id
    ) == [("group:laptop/ops", current_rev)]


def test_screening_unavailable_defers_metadata_and_edit_without_blocking_other_work(
    nodes: tuple[Network, Machine, Machine, Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    network, home, studio, _ = nodes
    studio.join("lee", "studio-lee")
    studio.join("kai", "studio-kai")
    home.ok("federation", "sync")
    _create(home, "studio/sam", "studio/lee", "studio/kai")
    home.as_("sam", "group", "create", "ops2", "--members", "studio/sam")
    home.ok("federation", "sync")

    _enable_receiver_screening(studio)
    studio_calls: list[str] = []

    def studio_down(_config: object, _subject: object, body: str, *_rest: object) -> ScreenResult:
        studio_calls.append(body)
        raise CallboardError("provider down", code="screening_unavailable")

    monkeypatch.setattr("callboard.cli.federation.screen", studio_down)
    home.as_("sam", "group", "describe", "ops", "first metadata desc")
    home.as_("sam", "group", "describe", "ops2", "second metadata desc")
    home.as_("sam", "group", "remove", "ops", "studio/lee")

    first_sync = home.call("federation", "sync", "studio")
    assert first_sync.code == 1
    assert first_sync.json()["peers"][0]["outbox"]["error"]["code"] == "screening_unavailable"
    assert len(studio_calls) == 1
    assert studio.rows("SELECT handle, active FROM group_memberships WHERE handle = 'lee'") == [
        ("lee", 0)
    ]
    assert len(network.queued(home, GROUP_METADATA)) == 2

    text_code = run(["federation", "sync", "studio"], home.runtime)
    text_out, text_err = home.capture.readouterr()
    assert text_code == 1
    assert "outbox:" in text_out
    assert "screening" in text_err

    allowed = _record_screenings(monkeypatch, ScreenResult("allow", "test/receiver", 0.05, None))
    home.ok("federation", "sync", "studio")
    assert sorted(allowed) == ["first metadata desc", "second metadata desc"]
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["description"] == (
        "first metadata desc"
    )
    assert studio.as_("sam", "group", "info", "laptop/ops2")["group"]["description"] == (
        "second metadata desc"
    )
    assert network.queued(home, GROUP_METADATA) == []

    _enable_receiver_screening(home)
    home_calls: list[str] = []

    def home_down(_config: object, _subject: object, body: str, *_rest: object) -> ScreenResult:
        home_calls.append(body)
        raise CallboardError("provider down", code="screening_unavailable")

    monkeypatch.setattr("callboard.cli.federation.screen", home_down)
    monkeypatch.setattr(
        "callboard.cli.context.screen",
        lambda *_args: ScreenResult("allow", "test/local", 0.05, None),
    )
    studio.as_("sam", "group", "describe", "laptop/ops", "remote edit one")
    studio.as_("sam", "group", "describe", "laptop/ops2", "remote edit two")
    studio.as_("sam", "group", "remove", "laptop/ops", "kai")

    edit_sync = studio.call("federation", "sync", "laptop")
    assert edit_sync.code == 1
    assert edit_sync.json()["peers"][0]["outbox"]["error"]["code"] == "screening_unavailable"
    assert len(home_calls) == 1
    assert home.rows(
        "SELECT handle, active FROM group_memberships WHERE handle = 'studio/kai'"
    ) == [("studio/kai", 0)]
    assert len(network.queued(studio, GROUP_EDIT)) == 2

    edit_allowed = _record_screenings(
        monkeypatch, ScreenResult("allow", "test/receiver", 0.05, None)
    )
    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert sorted(edit_allowed) == [
        "remote edit one",
        "remote edit one",
        "remote edit two",
        "remote edit two",
    ]
    assert home.as_("sam", "group", "info", "ops")["group"]["description"] == "remote edit one"
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["description"] == (
        "remote edit one"
    )
    assert home.as_("sam", "group", "info", "ops2")["group"]["description"] == "remote edit two"
    assert network.queued(studio, GROUP_EDIT) == []


def test_unchanged_edit_at_revision_zero_flushes_upgraded_metadata(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    network, home, studio, _ = nodes
    home.as_("sam", "group", "create", "ops", "--members", "sam", "--description", "legacy text")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    with closing(open_store(home.store)) as conn:
        conn.execute("DELETE FROM federation_outbox WHERE operation = 'group_metadata'")
        conn.execute("UPDATE group_instances SET metadata_revision = 0")
        conn.commit()
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["description"] is None

    home.as_("sam", "group", "describe", "ops", "legacy text")
    assert home.rows(
        "SELECT metadata_revision FROM group_instances WHERE conversation_id = 'group:ops'"
    ) == [(1,)]
    assert len(network.queued(home, GROUP_METADATA)) == 1
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["description"] == "legacy text"

    home.as_("sam", "group", "describe", "ops", "legacy text")
    assert home.rows(
        "SELECT metadata_revision FROM group_instances WHERE conversation_id = 'group:ops'"
    ) == [(1,)]
    assert network.queued(home, GROUP_METADATA) == []

    home.as_("sam", "group", "create", "ops2", "--members", "sam,studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "ops2", "ops2")
    home.as_("sam", "group", "describe", "ops2", "")
    assert home.rows(
        "SELECT metadata_revision FROM group_instances WHERE conversation_id = 'group:ops2'"
    ) == [(0,)]
    assert network.queued(home, GROUP_METADATA) == []

    home.as_("sam", "group", "rename", "ops2", "crew2")
    with closing(open_store(home.store)) as conn:
        conn.execute("DELETE FROM federation_outbox WHERE operation = 'group_metadata'")
        conn.execute(
            "UPDATE group_instances SET metadata_revision = 0 WHERE conversation_id = 'group:crew2'"
        )
        conn.commit()
    assert studio.as_("sam", "group", "info", "laptop/ops2")["group"]["name"] == "laptop/ops2"

    home.as_("sam", "group", "rename", "crew2", "crew2")
    assert home.rows(
        "SELECT metadata_revision FROM group_instances WHERE conversation_id = 'group:crew2'"
    ) == [(1,)]
    assert len(network.queued(home, GROUP_METADATA)) == 1
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/crew2")["group"]["name"] == "laptop/crew2"

    home.as_("sam", "group", "rename", "crew2", "crew2")
    assert home.rows(
        "SELECT metadata_revision FROM group_instances WHERE conversation_id = 'group:crew2'"
    ) == [(1,)]
    assert network.queued(home, GROUP_METADATA) == []


def test_replica_group_conflict_reports_metadata_rejection_without_description_text(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _network, home, studio, _ = nodes
    _create(home, "studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "rename", "ops", "crew")
    home.as_("sam", "group", "remove", "crew", "sam")

    home.as_("sam", "group", "create", "crew", "--members", "studio/sam")
    home.ok("federation", "sync")
    canary = "conflict-canary-description"
    home.as_("sam", "group", "rename", "crew", "ops")
    home.as_("sam", "group", "describe", "ops", canary)

    sync_json = home.call("federation", "sync", "studio")
    assert sync_json.code == 1
    assert canary not in sync_json.out
    assert canary not in sync_json.err
    outbox = sync_json.json()["peers"][0]["outbox"]
    assert outbox["failed"] == 1
    assert outbox["metadata_rejections"] == [
        {"group": "group:ops", "name": "ops", "error": "group_conflict"}
    ]

    canary_two = "conflict-canary-description-two"
    home.as_("sam", "group", "describe", "ops", canary_two)
    text_code = run(["federation", "sync", "studio"], home.runtime)
    text_out, text_err = home.capture.readouterr()
    assert text_code == 1
    assert "studio outbox: metadata group:ops (name ops): group_conflict" in text_err
    assert canary_two not in text_out
    assert canary_two not in text_err

    home.as_("sam", "group", "rename", "ops", "ops-free")
    home.ok("federation", "sync")
    info = studio.as_("sam", "group", "info", "laptop/ops-free")["group"]
    assert (info["name"], info["description"]) == ("laptop/ops-free", canary_two)


def _joining(machine: Machine, conversation_id: str) -> tuple[bool | None, bool | None]:
    found = next(
        item
        for item in machine.ok("admin", "conversations")["conversations"]
        if item["id"] == conversation_id
    )
    return found["open"], found["remote_open"]


def test_a_replica_reports_the_remote_joining_its_home_announced(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.as_("sam", "group", "create", "ops", "--open", "--remote-open", "--members", "studio/sam")
    home.as_("sam", "group", "create", "private", "--members", "studio/sam")
    home.ok("federation", "sync")
    assert (_joining(home, LOCAL), _joining(home, "group:private")) == (
        (True, True),
        (False, False),
    )
    assert (_joining(studio, REMOTE), _joining(studio, "group:laptop/private")) == (
        (False, True),
        (False, False),
    )
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["open"] is False


def test_a_retired_group_is_closed_until_a_new_generation_opens(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _, _ = nodes
    home.as_("sam", "group", "create", "ops", "--open", "--remote-open")
    _send(home, "kept in history")
    home.as_("sam", "group", "leave", "ops")
    with closing(open_store(home.store)) as conn:
        conn.execute("UPDATE conversations SET open = 1")
    assert _joining(home, LOCAL) == (False, False)
    home.as_("sam", "group", "create", "ops", "--remote-open")
    assert _joining(home, LOCAL) == (False, True)


def test_retired_open_shared_and_formerly_shared_groups_are_not_joinable_or_listed(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, _studio, _ = nodes
    home.join("lee", "home-lee")
    home.join("outsider", "home-out")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "open-shared", "--open", "--members", "lee,studio/sam")
    home.ok("federation", "sync")
    m1 = _send(home, "v1 open shared post", group="open-shared")
    m1_reply = _send(home, "v1 reply", "--reply-to", m1, group="open-shared")
    home.ok("federation", "sync")
    home.as_("sam", "group", "remove", "open-shared", "studio/sam")
    home.as_("sam", "group", "remove", "open-shared", "lee")
    home.as_("sam", "group", "leave", "open-shared")

    assert home.rows("SELECT open FROM conversations WHERE id = 'group:open-shared'") == [(0,)]
    for actor in ("sam", "lee", "outsider"):
        assert home.as_(actor, "group", "list")["groups"] == []
        assert home.as_(actor, "group", "list", "--include-archived")["groups"] == []
        _error(home, "conversation_not_found", "--as", actor, "group", "info", "open-shared")
        _error(home, "conversation_not_found", "--as", actor, "group", "join", "open-shared")

    for actor in ("sam", "lee"):
        assert [m["id"] for m in home.history(actor, "group:open-shared")] == [m1]
        assert [m["id"] for m in home.thread(actor, m1)] == [m1, m1_reply]
        assert [
            m["message_id"] for m in home.as_(actor, "search", "v1 open shared")["matches"]
        ] == [m1]
        assert [
            m["message_id"]
            for m in home.as_(actor, "search", "v1 open", "--in", "group:open-shared")["matches"]
        ] == [m1]
        assert home.as_(actor, "read", m1, "--peek")["messages"][0]["id"] == m1

    home.as_("sam", "group", "create", "open-shared", "--open", "--members", "lee")
    home.as_("sam", "group", "send", "open-shared", "local v2 post")
    home.as_("sam", "group", "remove", "open-shared", "lee")
    home.as_("sam", "group", "leave", "open-shared")

    assert home.rows("SELECT open FROM conversations WHERE id = 'group:open-shared'") == [(0,)]
    for actor in ("sam", "outsider"):
        assert home.as_(actor, "group", "list")["groups"] == []
        _error(home, "conversation_not_found", "--as", actor, "group", "info", "open-shared")
        _error(home, "conversation_not_found", "--as", actor, "group", "join", "open-shared")
    assert [m["id"] for m in home.history("sam", "group:open-shared")] == [m1]

    home.as_("sam", "group", "create", "old-open", "--open", "--members", "studio/sam")
    home.ok("federation", "sync")
    m2 = _send(home, "renamed retired post", group="old-open")
    home.as_("sam", "group", "rename", "old-open", "new-open")
    home.as_("sam", "group", "remove", "new-open", "studio/sam")
    home.as_("sam", "group", "leave", "new-open")

    with closing(open_store(home.store)) as conn:
        conn.execute(
            "UPDATE conversations SET open = 1, archived = 1"
            " WHERE id IN ('group:open-shared', 'group:new-open')"
        )
        conn.commit()

    for actor in ("sam", "outsider"):
        assert home.as_(actor, "group", "list")["groups"] == []
        assert home.as_(actor, "group", "list", "--include-archived")["groups"] == []
        for name in ("open-shared", "new-open", "old-open"):
            for action in ("info", "join"):
                refused = home.call("--as", actor, "group", action, name)
                assert refused.code == 3
                error = refused.json()["error"]
                assert error["code"] == "conversation_not_found"
                assert error["message"] == f"no conversation group:{name}"

    assert [m["id"] for m in home.history("sam", "group:new-open")] == [m2]
    assert [m["id"] for m in home.history("sam", "group:old-open")] == [m2]
    assert [
        m["message_id"]
        for m in home.as_("sam", "search", "renamed retired", "--include-archived")["matches"]
    ] == [m2]
    assert [
        m["message_id"]
        for m in home.as_("sam", "search", "renamed retired", "--in", "group:old-open")["matches"]
    ] == [m2]
    assert home.as_("sam", "read", m2, "--peek")["messages"][0]["id"] == m2


def test_recreating_retired_archived_group_starts_unarchived_at_home_and_replica(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("pat")
    home.join("lee", "home-lee")
    studio.join("pat")
    home.ok("federation", "sync")

    _create(home, "studio/sam")
    home.ok("federation", "sync")
    home.as_("pat", "archive", LOCAL)
    studio.as_("pat", "archive", REMOTE)
    assert home.as_("sam", "group", "list")["groups"] == []
    assert studio.as_("sam", "group", "list")["groups"] == []

    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.ok("federation", "sync")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    home.ok("federation", "sync")
    assert home.as_("sam", "group", "info", "ops")["group"]["archived"] is True
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["archived"] is True

    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "leave", "ops")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "ops", "--members", "lee")
    info_local = home.as_("sam", "group", "info", "ops")["group"]
    assert info_local["archived"] is False
    assert [g["name"] for g in home.as_("sam", "group", "list")["groups"]] == ["ops"]
    assert [c["id"] for c in home.as_("sam", "conversations")["conversations"]] == [LOCAL]

    home.as_("pat", "archive", LOCAL)
    assert home.as_("sam", "group", "list")["groups"] == []
    home.as_("sam", "group", "remove", "ops", "lee")
    home.as_("sam", "group", "leave", "ops")

    home.as_("sam", "group", "create", "ops", "--members", "studio/sam")
    assert home.as_("sam", "group", "info", "ops")["group"]["archived"] is False
    assert [g["name"] for g in home.as_("sam", "group", "list")["groups"]] == ["ops"]

    home.ok("federation", "sync")
    info_replica = studio.as_("sam", "group", "info", "laptop/ops")["group"]
    assert info_replica["archived"] is False
    assert [g["name"] for g in studio.as_("sam", "group", "list")["groups"]] == ["laptop/ops"]
    assert [c["id"] for c in studio.as_("sam", "conversations")["conversations"]] == [REMOTE]

    home.as_("sam", "group", "rename", "ops", "crew")
    home.ok("federation", "sync")
    studio.as_("pat", "archive", "group:laptop/crew")
    assert studio.as_("sam", "group", "info", "laptop/crew")["group"]["archived"] is True
    home.as_("sam", "group", "rename", "crew", "ops")
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "leave", "ops")
    home.as_("sam", "group", "create", "ops", "--members", "studio/sam")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["archived"] is False
    assert [g["name"] for g in studio.as_("sam", "group", "list")["groups"]] == ["laptop/ops"]


def test_group_info_counts_local_sharing_late_join_and_absence(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("late", "home-late")
    home.join("former", "home-former")
    home.join("outsider", "home-out")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "ops", "--open", "--members", "former")
    _send(home, "local one")
    _send(home, "local two")
    assert home.as_("sam", "group", "info", "ops")["group"]["messages"] == 2
    assert home.as_("outsider", "group", "info", "ops")["group"]["messages"] == 2

    home.as_("former", "group", "leave", "ops")
    home.as_("sam", "group", "add", "ops", "studio/sam")
    home.ok("federation", "sync")
    assert home.as_("sam", "group", "info", "ops")["group"]["messages"] == 2
    assert home.as_("former", "group", "info", "ops")["group"]["messages"] == 0
    assert home.as_("outsider", "group", "info", "ops")["group"]["messages"] == 0
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 0

    _send(home, "shared three")
    home.ok("federation", "sync")
    assert home.as_("sam", "group", "info", "ops")["group"]["messages"] == 3
    assert home.as_("outsider", "group", "info", "ops")["group"]["messages"] == 0
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 1

    home.as_("late", "group", "join", "ops")
    assert home.as_("late", "group", "info", "ops")["group"]["messages"] == 0
    _send(home, "shared four for late")
    assert home.as_("late", "group", "info", "ops")["group"]["messages"] == 1
    assert home.as_("sam", "group", "info", "ops")["group"]["messages"] == 4

    home.as_("late", "group", "leave", "ops")
    _send(home, "shared five during absence")
    late_nonmember = home.as_("late", "group", "info", "ops")["group"]
    assert (late_nonmember["joined"], late_nonmember["members"], late_nonmember["messages"]) == (
        False,
        None,
        1,
    )
    assert home.as_("outsider", "group", "info", "ops")["group"]["messages"] == 0

    home.as_("late", "group", "join", "ops")
    assert home.as_("late", "group", "info", "ops")["group"]["messages"] == 1
    _send(home, "shared six after rejoin")
    assert home.as_("late", "group", "info", "ops")["group"]["messages"] == 2
    assert home.as_("sam", "group", "info", "ops")["group"]["messages"] == 6


def test_group_info_counts_recreation_and_sharing_transition(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    home.join("lee", "home-lee")
    home.join("late", "home-late")
    home.join("outsider", "home-out")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "ops", "--open", "--members", "late,studio/sam")
    home.ok("federation", "sync")
    p1 = _send(home, "v1 one")
    p2 = _send(home, "v1 two")
    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "remove", "ops", "late")
    home.as_("sam", "group", "leave", "ops")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "ops", "--open", "--members", "lee")
    for actor in ("sam", "lee", "late", "outsider"):
        assert home.as_(actor, "group", "info", "ops")["group"]["messages"] == 0

    _send(home, "v2 local one")
    _send(home, "v2 local two")
    for actor in ("sam", "lee", "late", "outsider"):
        assert home.as_(actor, "group", "info", "ops")["group"]["messages"] == 2

    home.as_("sam", "group", "add", "ops", "studio/sam")
    home.ok("federation", "sync")
    assert home.as_("sam", "group", "info", "ops")["group"]["messages"] == 2
    assert home.as_("lee", "group", "info", "ops")["group"]["messages"] == 2
    assert home.as_("late", "group", "info", "ops")["group"]["messages"] == 0
    assert home.as_("outsider", "group", "info", "ops")["group"]["messages"] == 0
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 0

    home.as_("late", "group", "join", "ops")
    _send(home, "v2 shared three")
    home.as_("late", "group", "leave", "ops")
    assert home.as_("late", "group", "info", "ops")["group"]["messages"] == 1
    assert home.as_("sam", "group", "info", "ops")["group"]["messages"] == 3

    home.as_("sam", "group", "remove", "ops", "studio/sam")
    home.as_("sam", "group", "remove", "ops", "lee")
    home.as_("sam", "group", "leave", "ops")
    home.as_("sam", "group", "create", "ops", "--open", "--members", "studio/sam")
    for actor in ("sam", "late", "outsider"):
        assert home.as_(actor, "group", "info", "ops")["group"]["messages"] == 0

    assert {p1, p2} <= {m["id"] for m in home.history("sam", LOCAL)}
    assert len(home.history("late", LOCAL)) == 3


def test_group_info_replica_audiences_queued_submissions_and_recreation(
    nodes: tuple[Network, Machine, Machine, Machine],
) -> None:
    _, home, studio, _ = nodes
    studio.join("lee", "studio-lee")
    home.ok("federation", "sync")

    _create(home, "studio/sam")
    home.ok("federation", "sync")
    _send(home, "before lee joined")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 1
    _error(studio, "conversation_not_found", "--as", "lee", "group", "info", "laptop/ops")

    home.as_("sam", "group", "add", "ops", "studio/lee")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 1
    assert studio.as_("lee", "group", "info", "laptop/ops")["group"]["messages"] == 0

    _send(home, "visible to both")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 2
    assert studio.as_("lee", "group", "info", "laptop/ops")["group"]["messages"] == 1

    _send(studio, "sam queued submission", group="laptop/ops")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 3
    assert studio.as_("lee", "group", "info", "laptop/ops")["group"]["messages"] == 1

    studio.ok("federation", "sync")
    home.ok("federation", "sync")
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 3
    assert studio.as_("lee", "group", "info", "laptop/ops")["group"]["messages"] == 2

    home.as_("sam", "group", "remove", "ops", "studio/sam")
    _send(studio, "sam post rejected after removal", group="laptop/ops")
    failed = studio.call("federation", "sync")
    assert failed.code == 1
    assert studio.as_("sam", "group", "info", "laptop/ops")["group"]["messages"] == 4
    assert studio.as_("lee", "group", "info", "laptop/ops")["group"]["messages"] == 2

    home.as_("sam", "group", "remove", "ops", "studio/lee")
    home.as_("sam", "group", "leave", "ops")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "ops", "--members", "studio/lee")
    home.ok("federation", "sync")
    assert studio.as_("lee", "group", "info", "laptop/ops")["group"]["messages"] == 0
    _error(studio, "conversation_not_found", "--as", "sam", "group", "info", "laptop/ops")

    _send(home, "v2 post for lee")
    home.ok("federation", "sync")
    assert studio.as_("lee", "group", "info", "laptop/ops")["group"]["messages"] == 1
    assert len(studio.history("sam", REMOTE)) == 4


def test_group_list_and_info_on_pre_shared_and_v10_readonly_schemas(tmp_path: Path) -> None:
    v2_path = tmp_path / "v2.sqlite3"
    with closing(connect(v2_path)) as conn:
        migrate(conn, MIGRATIONS[:2])
        with conn:
            conn.executemany(
                "INSERT INTO participants (handle, kind, route, created_at)"
                " VALUES (?, 'agent', ?, ?)",
                [("enki", "s-enki", CLOCK), ("outsider", "s-out", CLOCK)],
            )
            conn.execute(
                "INSERT INTO conversations (id, kind, name, created_by, created_at)"
                " VALUES ('group:lobby', 'group', 'lobby', 'enki', ?)",
                (CLOCK,),
            )
            conn.execute(
                "INSERT INTO members (conversation_id, handle, role, joined_at)"
                " VALUES ('group:lobby', 'enki', 'member', ?)",
                (CLOCK,),
            )
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
                " VALUES ('cb_v2_1', 'group:lobby', 'enki', 'hello v2', ?)",
                (CLOCK,),
            )
    v2_ro = open_readonly(v2_path)
    assert v2_ro is not None
    with closing(v2_ro):
        assert schema_version(v2_ro) == 2
        assert [
            g.conversation.id
            for g in list_groups(v2_ro, "enki", project=None, include_archived=False)
        ] == ["group:lobby"]
        assert list_groups(v2_ro, "outsider", project=None, include_archived=False) == []
        assert group_info(v2_ro, "group:lobby", "enki").messages == 1

    v10_path = tmp_path / "v10.sqlite3"
    with closing(connect(v10_path)) as conn:
        migrate(conn, MIGRATIONS[:10])
        with conn:
            conn.executemany(
                "INSERT INTO participants (handle, kind, route, created_at, last_active_at)"
                " VALUES (?, 'agent', ?, ?, ?)",
                [
                    ("enki", "s-enki", CLOCK, CLOCK),
                    ("former", "s-former", CLOCK, CLOCK),
                    ("outsider", "s-out", CLOCK, CLOCK),
                ],
            )
            conn.executemany(
                "INSERT INTO conversations (id, kind, name, created_by, created_at, open)"
                " VALUES (?, 'group', ?, 'enki', ?, 1)",
                [
                    ("group:retired-open", "retired-open", CLOCK),
                    ("group:shared", "shared", CLOCK),
                    ("group:recreated-local", "recreated-local", CLOCK),
                    ("group:local", "local", CLOCK),
                ],
            )
            conn.executemany(
                "INSERT INTO members (conversation_id, handle, role, joined_at)"
                " VALUES (?, 'enki', 'member', ?)",
                [("group:shared", CLOCK), ("group:recreated-local", CLOCK), ("group:local", CLOCK)],
            )
            conn.executemany(
                "INSERT INTO group_instances"
                " (id, conversation_id, home, name, version, shared, remote_open, retired)"
                " VALUES (?, ?, 'laptop', ?, ?, ?, 0, ?)",
                [
                    ("gi_ret", "group:retired-open", "retired-open", 1, 1, 1),
                    ("gi_sh_v1", "group:shared", "shared", 1, 1, 1),
                    ("gi_sh_v2", "group:shared", "shared", 2, 1, 0),
                    ("gi_loc_v1", "group:recreated-local", "recreated-local", 1, 1, 1),
                    ("gi_loc_v2", "group:recreated-local", "recreated-local", 2, 0, 0),
                ],
            )
            conn.executemany(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
                " VALUES (?, ?, 'enki', 'msg', ?)",
                [
                    ("cb_v10_1", "group:shared", CLOCK),
                    ("cb_v10_2", "group:shared", CLOCK),
                    ("cb_v10_3", "group:shared", CLOCK),
                    ("cb_v10_4", "group:recreated-local", CLOCK),
                    ("cb_v10_5", "group:recreated-local", CLOCK),
                    ("cb_v10_6", "group:local", CLOCK),
                ],
            )
            conn.executemany(
                "INSERT INTO group_posts (message_id, instance_id, position) VALUES (?, ?, ?)",
                [
                    ("cb_v10_1", "gi_sh_v1", 1),
                    ("cb_v10_2", "gi_sh_v2", 1),
                    ("cb_v10_3", "gi_sh_v2", 2),
                    ("cb_v10_4", "gi_loc_v1", 1),
                    ("cb_v10_5", "gi_loc_v2", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO group_audience (message_id, handle, revision) VALUES (?, ?, 1)",
                [
                    ("cb_v10_1", "enki"),
                    ("cb_v10_1", "former"),
                    ("cb_v10_2", "enki"),
                    ("cb_v10_2", "former"),
                    ("cb_v10_3", "enki"),
                ],
            )
    v10_ro = open_readonly(v10_path)
    assert v10_ro is not None
    with closing(v10_ro):
        assert schema_version(v10_ro) == 10
        listed = [
            g.conversation.id
            for g in list_groups(v10_ro, "outsider", project=None, include_archived=False)
        ]
        assert listed == ["group:local", "group:recreated-local", "group:shared"]
        with pytest.raises(CallboardError) as retired_err:
            group_info(v10_ro, "group:retired-open", "outsider")
        assert retired_err.value.code == "conversation_not_found"
        assert group_info(v10_ro, "group:shared", "enki").messages == 2
        assert group_info(v10_ro, "group:shared", "former").messages == 1
        assert group_info(v10_ro, "group:shared", "outsider").messages == 0
        assert group_info(v10_ro, "group:recreated-local", "enki").messages == 1
        assert group_info(v10_ro, "group:recreated-local", "outsider").messages == 1
        assert group_info(v10_ro, "group:local", "outsider").messages == 1


def test_group_list_and_info_on_v13_and_v16_readonly_schemas(tmp_path: Path) -> None:
    v13_path = tmp_path / "v13.sqlite3"
    with closing(connect(v13_path)) as conn:
        migrate(conn, MIGRATIONS[:13])
        with conn:
            conn.executemany(
                "INSERT INTO participants (handle, kind, route, created_at, last_active_at)"
                " VALUES (?, 'agent', ?, ?, ?)",
                [("enki", "s-enki", CLOCK, CLOCK), ("outsider", "s-out", CLOCK, CLOCK)],
            )
            conn.execute(
                "INSERT INTO conversations (id, kind, name, created_by, created_at, open)"
                " VALUES ('group:legacy', 'group', 'legacy', 'enki', ?, 1)",
                (CLOCK,),
            )
            conn.execute(
                "INSERT INTO members (conversation_id, handle, role, joined_at)"
                " VALUES ('group:legacy', 'enki', 'member', ?)",
                (CLOCK,),
            )
            conn.execute(
                "INSERT INTO group_instances"
                " (id, conversation_id, home, name, version, shared, remote_open, retired,"
                " legacy_through)"
                " VALUES ('gi_leg', 'group:legacy', 'laptop', 'legacy', 1, 1, 0, 0, 1)"
            )
            conn.execute(
                "INSERT INTO group_legacy_members (instance_id, handle, revision)"
                " VALUES ('gi_leg', 'enki', 1)"
            )
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
                " VALUES ('cb_v13_1', 'group:legacy', 'enki', 'legacy post', ?)",
                (CLOCK,),
            )
            conn.execute(
                "INSERT INTO group_posts (message_id, instance_id, position)"
                " VALUES ('cb_v13_1', 'gi_leg', 1)"
            )
    v13_ro = open_readonly(v13_path)
    assert v13_ro is not None
    with closing(v13_ro):
        assert schema_version(v13_ro) == 13
        assert group_info(v13_ro, "group:legacy", "enki").messages == 1
        assert group_info(v13_ro, "group:legacy", "outsider").messages == 0

    v16_path = tmp_path / "v16.sqlite3"
    with closing(connect(v16_path)) as conn:
        migrate(conn, MIGRATIONS[:16])
        with conn:
            conn.execute(
                "INSERT INTO participants (handle, kind, route, created_at, last_active_at)"
                " VALUES ('enki', 'agent', 's-enki', ?, ?)",
                (CLOCK, CLOCK),
            )
            conn.executemany(
                "INSERT INTO conversations (id, kind, name, created_by, created_at, open, archived)"
                " VALUES (?, 'group', ?, 'enki', ?, 1, 1)",
                [("group:arch-ret", "arch-ret", CLOCK), ("group:arch-live", "arch-live", CLOCK)],
            )
            conn.execute(
                "INSERT INTO members (conversation_id, handle, role, joined_at)"
                " VALUES ('group:arch-live', 'enki', 'member', ?)",
                (CLOCK,),
            )
            conn.execute(
                "INSERT INTO group_instances"
                " (id, conversation_id, home, name, version, shared, remote_open, retired)"
                " VALUES ('gi_ar', 'group:arch-ret', 'laptop', 'arch-ret', 1, 1, 0, 1)"
            )
    v16_ro = open_readonly(v16_path)
    assert v16_ro is not None
    with closing(v16_ro):
        assert schema_version(v16_ro) == 16
        assert list_groups(v16_ro, "enki", project=None, include_archived=False) == []
        assert [
            g.conversation.id
            for g in list_groups(v16_ro, "enki", project=None, include_archived=True)
        ] == ["group:arch-live"]
        info_v16 = group_info(v16_ro, "group:arch-live", "enki")
        assert (info_v16.conversation.archived, info_v16.attention, info_v16.messages) == (
            True,
            "mentions",
            0,
        )


def test_remote_membership_changes_report_id_after_concurrent_rename_and_hide_nonmember_join(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network, home, studio, _ = nodes
    studio.join("lee", "studio-lee")
    studio.join("kai", "studio-kai")
    home.ok("federation", "sync")

    home.as_("sam", "group", "create", "ops", "--members", "studio/sam", "--remote-open")
    home.ok("federation", "sync")

    home.as_("sam", "group", "rename", "ops", "crew")
    pending_sync: list[bool] = []

    def sync_then_change(
        conn: sqlite3.Connection,
        request: MembershipRequest,
        federation: Federation | None,
    ) -> MembershipResult:
        if pending_sync:
            pending_sync.pop(0)
            home.ok("federation", "sync")
        return change_group(conn, request, federation)

    monkeypatch.setattr("callboard.cli.chat.change_group", sync_then_change)

    pending_sync.append(True)
    added = studio.as_("sam", "group", "add", "laptop/ops", "studio/lee")
    assert (added["conversation"], added["queued"]) == ("group:laptop/crew", True)
    studio.ok("federation", "sync")
    home.ok("federation", "sync")

    home.as_("sam", "group", "rename", "crew", "core")
    pending_sync.append(True)
    removed = _run_text(studio, "--as", "sam", "group", "remove", "laptop/crew", "studio/lee")
    assert removed == (0, "queued remove for lee at group:laptop/core\n", "")
    studio.ok("federation", "sync")
    home.ok("federation", "sync")

    home.as_("sam", "group", "rename", "core", "ring")
    pending_sync.append(True)
    repeat_join = studio.as_("sam", "group", "join", "laptop/core")
    assert (repeat_join["conversation"], repeat_join["joined"]) == ("group:laptop/ring", False)

    home.as_("sam", "group", "rename", "ring", "vault")
    pending_sync.append(True)
    left = _run_text(studio, "--as", "sam", "group", "leave", "laptop/ring")
    assert left == (0, "queued leave for sam at group:laptop/vault\n", "")

    home.as_("sam", "group", "rename", "vault", "secret")
    pending_sync.append(True)
    nonmember_online = studio.as_("kai", "group", "join", "laptop/ops")
    assert (nonmember_online["conversation"], nonmember_online["queued"]) == (
        "group:laptop/ops",
        True,
    )

    network.offline.add("laptop")
    nonmember_cached = _run_text(studio, "--as", "kai", "group", "join", "laptop/ops")
    assert nonmember_cached == (0, "queued join for kai at group:laptop/ops\n", "")
    network.offline.clear()

    home.as_("sam", "group", "add", "secret", "studio/kai")
    home.as_("sam", "group", "rename", "secret", "admitted")
    pending_sync.append(True)
    raced_active = studio.as_("kai", "group", "join", "laptop/ops")
    assert (raced_active["conversation"], raced_active["joined"]) == (
        "group:laptop/admitted",
        False,
    )
    assert "queued" not in raced_active


def test_home_shared_group_membership_reports_id_after_concurrent_rename(
    nodes: tuple[Network, Machine, Machine, Machine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, home, _, _ = nodes
    home.join("bob", "home-bob")
    home.as_("sam", "group", "create", "ops", "--members", "studio/sam", "--open")
    home.ok("federation", "sync")

    pending_rename: list[tuple[str, str]] = []

    def rename_then_change(
        conn: sqlite3.Connection,
        request: MembershipRequest,
        federation: Federation | None,
    ) -> MembershipResult:
        if pending_rename:
            old_name, new_name = pending_rename.pop(0)
            home.as_("sam", "group", "rename", old_name, new_name)
        return change_group(conn, request, federation)

    monkeypatch.setattr("callboard.cli.chat.change_group", rename_then_change)

    pending_rename.append(("ops", "standup"))
    joined = home.as_("bob", "group", "join", "ops")
    assert (joined["conversation"], joined["joined"]) == ("group:standup", True)

    pending_rename.append(("standup", "daily"))
    repeat_add = home.as_("sam", "group", "add", "standup", "bob")
    assert (repeat_add["conversation"], repeat_add["added"]) == ("group:daily", False)

    pending_rename.append(("daily", "team"))
    removed = _run_text(home, "--as", "sam", "group", "remove", "daily", "bob")
    assert removed == (0, "removed bob from group:team\n", "")

    assert home.as_("sam", "group", "remove", "team", "studio/sam")["conversation"] == "group:team"
    pending_rename.append(("team", "last"))
    retired = _run_text(home, "--as", "sam", "group", "remove", "team", "sam")
    assert retired == (
        0,
        "removed sam from group:last\ngroup:last had no members left and is gone; its name is free\n",
        "",
    )
