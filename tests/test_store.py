import json
import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from callboard import store
from callboard.conversations import aliases_of, canonical_id, conversation, ensure_dm
from callboard.errors import CallboardError
from callboard.federation_store import next_work
from callboard.group_store import bump_metadata_revision, group_by_id, set_metadata_revision
from callboard.messages import message, read_message
from callboard.models import Message, Participant, RosterEntry
from callboard.receipts import receipts
from callboard.store import (
    BUSY_TIMEOUT_SECONDS,
    MIGRATIONS,
    SIDECAR_ATTEMPTS,
    WAL_RETRY_SECONDS,
    addressable_participant,
    connect,
    enable_wal,
    export_local_roster,
    has_aliases,
    has_screening_audit,
    join_participant,
    local_roster_revision,
    migrate,
    migrate_invitations,
    open_readonly,
    open_receiver_store,
    open_store,
    participant,
    participants,
    peer_snapshot,
    pin_machine,
    prune_candidates,
    prune_participants,
    read_transaction,
    record_agent_activity,
    redact_message,
    redaction_queue,
    redaction_scan,
    replace_peer_snapshot,
    require_invitation,
    schema_version,
    write,
)
from helpers import CLOCK, NEXT_WEEK

TABLES = [
    "attachments",
    "away",
    "binding_guard",
    "conversation_aliases",
    "conversations",
    "deletion_recipients",
    "federation_capacity",
    "federation_deliveries",
    "federation_outbox",
    "group_audience",
    "group_changes",
    "group_instances",
    "group_legacy_members",
    "group_memberships",
    "group_posts",
    "group_reports",
    "group_revocations",
    "invitations",
    "local_roster_revision",
    "members",
    "mentions",
    "message_deletions",
    "message_origins",
    "message_redactions",
    "messages",
    "meta",
    "observer_messages",
    "participants",
    "peer_directory",
    "peer_refresh",
    "peer_roster",
    "receipts",
    "screening_audit",
    "thread_follows",
]


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        " ORDER BY name"
    )
    return [row[0] for row in rows]


def test_redaction_cancels_origin_linked_work_and_preserves_unrelated_work(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES ('cb_000000000001', 'dm:alice:alice', 'alice', 'synthetic canary', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint) VALUES ('local', 'wire', 'cb_000000000001', 'fingerprint')"
        )
        for wire in ("wire", "other"):
            payload = json.dumps({"post": {"origin": {"machine": "local", "id": wire}}})
            conn.execute(
                "INSERT INTO federation_outbox (peer, operation, payload) VALUES ('peer', 'group_event', ?)",
                (payload,),
            )
        assert len(redaction_queue(conn, "cb_000000000001")) == 1
        assert redact_message(conn, "cb_000000000001", CLOCK) == (
            "synthetic canary",
            1,
        )
        assert conn.execute("SELECT body FROM messages").fetchone()[0] == "[redacted]"
        (remaining,) = conn.execute("SELECT payload FROM federation_outbox").fetchall()
        assert json.loads(remaining[0]) == {"post": {"origin": {"machine": "local", "id": "other"}}}
        assert redact_message(conn, "cb_000000000001", CLOCK) == (None, 0)


def test_redaction_rolls_back_when_a_queued_payload_cannot_be_inspected(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) "
            "VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) "
            "VALUES ('cb_000000000001', 'dm:alice:alice', 'alice', 'synthetic canary', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload) "
            "VALUES ('peer', 'group_event', '{}')"
        )
        with pytest.raises(CallboardError, match="cannot inspect queued message payload"):
            redact_message(conn, "cb_000000000001", CLOCK)
        assert conn.execute("SELECT body FROM messages").fetchone()[0] == "synthetic canary"
        assert conn.execute("SELECT count(*) FROM message_redactions").fetchone()[0] == 0


def test_redaction_refuses_unlinked_payload_without_an_origin(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) "
            "VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) "
            "VALUES ('cb_000000000001', 'dm:alice:alice', 'alice', 'synthetic', ?)",
            (CLOCK,),
        )
        payload = json.dumps({"post": {"origin": {"machine": "local", "id": "wire"}}})
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload) VALUES ('peer', 'group_event', ?)",
            (payload,),
        )
        with pytest.raises(CallboardError, match="cannot identify an unlinked queued message"):
            redact_message(conn, "cb_000000000001", CLOCK)
        assert conn.execute("SELECT body FROM messages").fetchone()[0] == "synthetic"
        assert conn.execute("SELECT count(*) FROM message_redactions").fetchone()[0] == 0


def test_redaction_rolls_back_body_and_queue_when_audit_insert_fails(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) "
            "VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) "
            "VALUES ('cb_000000000001', 'dm:alice:alice', 'alice', 'synthetic', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint) "
            "VALUES ('local', 'wire', 'cb_000000000001', 'fingerprint')"
        )
        payload = json.dumps({"post": {"origin": {"machine": "local", "id": "wire"}}})
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload) VALUES ('peer', 'group_event', ?)",
            (payload,),
        )
        conn.execute(
            "CREATE TRIGGER fail_redaction BEFORE INSERT ON message_redactions "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            redact_message(conn, "cb_000000000001", CLOCK)
        assert conn.execute("SELECT body FROM messages").fetchone()[0] == "synthetic"
        assert conn.execute("SELECT payload FROM federation_outbox").fetchone()[0] == payload
        assert conn.execute("SELECT count(*) FROM message_redactions").fetchone()[0] == 0


def test_redaction_preserves_unlinked_payload_of_another_known_origin(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) "
            "VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        for message_id in ("cb_000000000001", "cb_000000000002"):
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at) "
                "VALUES (?, 'dm:alice:alice', 'alice', 'synthetic', ?)",
                (message_id, CLOCK),
            )
        conn.execute(
            "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint) "
            "VALUES ('local', 'wire', 'cb_000000000002', 'fingerprint')"
        )
        payload = json.dumps({"post": {"origin": {"machine": "local", "id": "wire"}}})
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload) VALUES ('peer', 'group_event', ?)",
            (payload,),
        )
        assert redact_message(conn, "cb_000000000001", CLOCK) == ("synthetic", 0)
        assert conn.execute("SELECT count(*) FROM federation_outbox").fetchone()[0] == 1


def test_redaction_preserves_unconfirmed_started_delivery_state(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) "
            "VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) "
            "VALUES ('cb_000000000001', 'dm:alice:alice', 'alice', 'synthetic', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping) "
            "VALUES ('cb_000000000001', 'alice', 'none')"
        )
        conn.execute(
            "INSERT INTO federation_deliveries (message_id, recipient, peer, state, dispatch) "
            "VALUES ('cb_000000000001', 'alice', 'peer', 'queued', 'started')"
        )
        redact_message(conn, "cb_000000000001", CLOCK)
        result = conn.execute("SELECT state, error, dispatch FROM federation_deliveries").fetchone()
        assert tuple(result) == ("queued", None, "started")


def test_open_creates_a_private_store_at_the_current_schema(tmp_path: Path) -> None:
    path = tmp_path / "data" / "callboard.sqlite"
    conn = open_store(path)
    try:
        assert schema_version(conn) == len(MIGRATIONS)
        assert _tables(conn) == TABLES
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        conn.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_reopening_keeps_rows_and_version(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    conn = open_store(path)
    conn.execute(
        "INSERT INTO participants (handle, kind, route, created_at) VALUES ('a', 'human', NULL, 't')"
    )
    conn.close()
    conn = open_store(path)
    try:
        assert schema_version(conn) == len(MIGRATIONS)
        assert [row["handle"] for row in conn.execute("SELECT handle FROM participants")] == ["a"]
    finally:
        conn.close()


def test_a_later_migration_is_applied_forward_once(tmp_path: Path) -> None:
    conn = open_store(tmp_path / "callboard.sqlite")
    later = (*MIGRATIONS, ("ALTER TABLE participants ADD COLUMN note TEXT",))
    try:
        migrate(conn, later)
        migrate(conn, later)
        assert schema_version(conn) == len(MIGRATIONS) + 1
        columns = [row[1] for row in conn.execute("PRAGMA table_info(participants)")]
        assert columns[-1] == "note"
    finally:
        conn.close()


def test_invitation_only_v4_store_preserves_invites_and_gains_activity_and_federation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:3])
        conn.executescript(
            """CREATE TABLE invitations (
                id TEXT PRIMARY KEY,
                sender TEXT NOT NULL REFERENCES participants (handle),
                session_id TEXT NOT NULL,
                recipient TEXT REFERENCES participants (handle),
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                ping_state TEXT NOT NULL DEFAULT 'pending',
                bellhop_id TEXT,
                read_at TEXT
            );
            UPDATE meta SET value = '4' WHERE key = 'schema_version';
            INSERT INTO participants VALUES ('lead', 'human', NULL, 't');
            INSERT INTO invitations VALUES (
                'ci_000000000001', 'lead', 'session', NULL, 'crew invite', 't',
                'sent', 'bh_000000000001', 'later'
            );"""
        )
    with closing(open_store(path)) as conn:
        migrate_invitations(conn)
        item = require_invitation(conn, "ci_000000000001")
        assert (item.body, item.ping_state, item.bellhop_id, item.read_at, item.effective_ping) == (
            "crew invite",
            "sent",
            "bh_000000000001",
            "later",
            None,
        )
        assert dict(conn.execute("SELECT key, value FROM meta").fetchall()) == {
            "schema_version": str(len(MIGRATIONS)),
            "invitations_schema_version": "1",
        }
        assert tuple(
            conn.execute("SELECT last_active_at, pruned_at FROM participants").fetchone()
        ) == (
            "t",
            None,
        )
        _seed_roster(conn, "after-upgrade")
        assert peer_snapshot(conn, "studio").roster == (RosterEntry("alex", "agent"),)


def test_federation_preserves_pruning_screening_and_invitations_from_v5(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:5])
        migrate_invitations(conn)
        conn.executescript(
            """INSERT INTO participants (handle, kind, created_at, last_active_at, pruned_at) VALUES
                ('lead', 'agent', 'created', 'active', 'pruned'),
                ('reader', 'human', 'created', 'active', NULL);
            INSERT INTO conversations (id, kind, created_by, created_at)
                VALUES ('dm:lead:reader', 'dm', 'lead', 't');
            INSERT INTO messages (id, conversation_id, sender, body, created_at, flagged)
                VALUES ('cb_000000000001', 'dm:lead:reader', 'lead', 'checked', 't', 1);
            INSERT INTO screening_audit (attempt_id, conversation_id, sender, recipients,
                created_at, action)
                VALUES ('cb_000000000001', 'dm:lead:reader', 'lead', '["reader"]', 't', 'flag');
            INSERT INTO invitations (id, sender, session_id, body, created_at, effective_ping)
                VALUES ('ci_000000000001', 'lead', 'session', 'kept', 't', 'idle');"""
        )

    with closing(open_store(path)) as conn:
        item = require_invitation(conn, "ci_000000000001")
        assert (item.body, item.effective_ping) == ("kept", "idle")
        sent = message(conn, "cb_000000000001")
        assert sent is not None and (sent.body, sent.flagged) == ("checked", True)
        assert [
            tuple(row) for row in conn.execute("SELECT attempt_id, action FROM screening_audit")
        ] == [("cb_000000000001", "flag")]
        assert participant(conn, "lead", include_pruned=True) == Participant(
            "lead", "agent", None, "created", "pruned"
        )
        assert export_local_roster(conn) == (RosterEntry("reader", "human"),)


def _seed_roster(conn: sqlite3.Connection, refreshed_at: str) -> None:
    conn.execute("INSERT INTO peer_directory VALUES ('studio', ?)", (refreshed_at,))
    conn.execute(
        "INSERT INTO participants (handle, kind, created_at, peer)"
        " VALUES ('studio/alex', 'agent', ?, 'studio')",
        (refreshed_at,),
    )
    conn.execute("INSERT INTO peer_roster VALUES ('studio', 'studio/alex')")


@pytest.mark.parametrize("version", [4, 5, 12])
def test_federation_preview_gains_screening_and_pruning(tmp_path: Path, version: int) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:3])
        with write(conn):
            for statements in MIGRATIONS[5 : version + 2]:
                for statement in statements:
                    conn.execute(statement)
            conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (version,))
        pin_machine(conn, "laptop")
        _seed_roster(conn, "before-upgrade")
        conn.executescript(
            """INSERT INTO participants (handle, kind, created_at)
                VALUES ('lead', 'agent', 'before-upgrade');
            INSERT INTO conversations (id, kind, created_by, created_at)
                VALUES ('dm:lead:studio/alex', 'dm', 'lead', 'before-upgrade');
            INSERT INTO messages (id, conversation_id, sender, body, created_at)
                VALUES ('cb_000000000001', 'dm:lead:studio/alex', 'lead', 'hello', 'latest');"""
        )

    observer = open_readonly(path)
    assert observer is not None
    with closing(observer):
        assert schema_version(observer) == version + 2
        assert [item.handle for item in prune_candidates(observer, "z")] == ["lead"]

    with closing(open_store(path)) as conn:
        assert schema_version(conn) == len(MIGRATIONS)
        assert peer_snapshot(conn, "studio").roster == (RosterEntry("alex", "agent"),)
        sent = message(conn, "cb_000000000001")
        assert sent is not None and (sent.body, sent.flagged) == ("hello", False)
        [candidate] = prune_candidates(conn, "z")
        assert (candidate.handle, candidate.last_active_at) == ("lead", "latest")
        assert prune_participants(conn, [candidate], "now") == [candidate]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_refresh_tracking_migration_preserves_existing_peer_directory(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    roster = (RosterEntry("alex", "agent"),)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:6])
        pin_machine(conn, "laptop")
        _seed_roster(conn, "before-upgrade")

    with closing(open_store(path)) as conn:
        snapshot = peer_snapshot(conn, "studio")
        assert (snapshot.last_refresh, snapshot.roster) == ("before-upgrade", roster)


def test_delivery_migration_preserves_existing_chat_and_directory(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    prior = "2026-11-13T09:00:00Z"
    later = "2026-11-14T09:00:00Z"
    roster = (RosterEntry("alex", "agent"),)
    draft = Message("cb_000000000001", "", "alex", "before upgrade", None, prior)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:7])
        pin_machine(conn, "laptop")
        _seed_roster(conn, prior)
        for handle in ("alex", "sam"):
            join_participant(conn, handle, "human", None, prior)
        with write(conn):
            conversation_id = ensure_dm(conn, "alex", "sam", prior)
            sent = replace(draft, conversation_id=conversation_id)
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (sent.id, sent.conversation_id, sent.sender, sent.body, sent.created_at),
            )
            conn.execute(
                "INSERT INTO receipts (message_id, recipient, ping) VALUES (?, 'sam', 'none')",
                (sent.id,),
            )

    with closing(open_store(path)) as conn:
        assert read_message(conn, sent.id, "sam", later, peek=False)[1] == sent
        (receipt,) = receipts(conn, sent.id)
        assert (receipt.read_at, receipt.delivery) == (later, None)
        assert peer_snapshot(conn, "studio").roster == roster
        assert conn.execute("SELECT seq FROM messages WHERE id = ?", (sent.id,)).fetchone()[0] == 1


def test_addressability_migration_preserves_attribution_and_direct_peer_proofs(
    tmp_path: Path,
) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:12])
        pin_machine(conn, "laptop")
        _seed_roster(conn, "t")
        join_participant(conn, "local", "human", None, "t")
        conn.executemany(
            "INSERT INTO participants (handle, kind, created_at, peer) VALUES (?, 'human', 't', ?)",
            [("studio/direct", "studio"), ("studio/relayed", "studio"), ("office/home", "office")],
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at)"
            " VALUES ('dm:local:studio/direct', 'dm', 'studio/direct', 't'),"
            " ('group:office/ops', 'group', 'office/home', 't')"
        )
        conn.execute(
            "INSERT INTO group_instances"
            " (id, conversation_id, home, name, version, shared, remote_open)"
            " VALUES ('ops-id', 'group:office/ops', 'office', 'ops', 1, 1, 1)"
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000001', 'dm:local:studio/direct', 'studio/direct', 'direct', 't'),"
            " ('cb_000000000002', 'group:office/ops', 'studio/relayed', 'relayed', 't')"
        )
        conn.executemany(
            "INSERT INTO message_origins (machine, wire_id, message_id, fingerprint, relay_peer)"
            " VALUES ('studio', ?, ?, 'fingerprint', ?)",
            [("1" * 32, "cb_000000000001", "studio"), ("2" * 32, "cb_000000000002", "office")],
        )

    with closing(open_store(path)) as conn:
        assert [
            handle
            for handle in ("studio/alex", "studio/direct", "studio/relayed", "office/home")
            if addressable_participant(conn, handle) is not None
        ] == ["studio/alex", "studio/direct", "office/home"]
        historical = message(conn, "cb_000000000002")
        assert historical is not None
        assert historical.sender == "studio/relayed"


@pytest.mark.parametrize("version", [12, 13])
def test_capacity_migration_accounts_for_pending_outbox_work(tmp_path: Path, version: int) -> None:
    path = tmp_path / "callboard.sqlite"
    payload = '{"body":"bonjour café"}'
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:version])
        pending = conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload)"
            " VALUES ('studio', 'deliver_dm', ?) RETURNING seq",
            (payload,),
        ).fetchone()[0]

    def capacity(conn: sqlite3.Connection) -> tuple[object, ...]:
        return tuple(
            conn.execute(
                "SELECT pending_count, pending_bytes, relay_count, relay_bytes"
                " FROM federation_capacity"
            ).fetchone()
        )

    with closing(open_store(path)) as conn:
        assert capacity(conn) == (1, len(payload.encode()), 0, 0)
        relayed = conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload, relay)"
            " VALUES ('studio', 'group_report', '{}', 1) RETURNING seq"
        ).fetchone()[0]
        assert capacity(conn) == (2, len(payload.encode()) + 2, 1, 2)
        conn.execute("UPDATE federation_outbox SET payload = ? WHERE seq = ?", (payload, relayed))
        assert capacity(conn) == (2, 2 * len(payload.encode()), 1, len(payload.encode()))
        assert (
            conn.execute(
                "DELETE FROM federation_outbox WHERE seq = ? RETURNING payload", (pending,)
            ).fetchone()[0]
            == payload
        )
        assert capacity(conn) == (1, len(payload.encode()), 1, len(payload.encode()))
        conn.execute("DELETE FROM federation_outbox WHERE seq = ?", (relayed,))
        assert capacity(conn) == (0, 0, 0, 0)


def test_a_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    newer = len(MIGRATIONS) + 1
    conn = open_store(path)
    conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (newer,))
    conn.close()
    with pytest.raises(CallboardError) as caught:
        open_store(path)
    assert (caught.value.code, caught.value.exit_code, str(caught.value)) == (
        "schema_too_new",
        1,
        (
            f"store schema version {newer} is newer than this callboard supports"
            f" ({len(MIGRATIONS)}); upgrade callboard"
        ),
    )


def test_an_unwritable_directory_makes_the_store_unavailable(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    with pytest.raises(CallboardError) as caught:
        open_store(locked / "callboard.sqlite")
    assert (caught.value.code, caught.value.exit_code) == ("store_unavailable", 1)
    assert str(caught.value).startswith(f"cannot open store {locked / 'callboard.sqlite'}: ")


def test_a_corrupt_file_makes_the_store_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    path.write_bytes(b"not a database, just some bytes that are long enough" * 20)
    with pytest.raises(CallboardError) as caught:
        open_store(path)
    assert caught.value.code == "store_unavailable"


def test_a_failed_write_rolls_back(tmp_path: Path) -> None:
    conn = open_store(tmp_path / "callboard.sqlite")
    try:
        with pytest.raises(sqlite3.IntegrityError), write(conn):
            conn.execute(
                "INSERT INTO participants (handle, kind, route, created_at)"
                " VALUES ('a', 'human', NULL, 't')"
            )
            conn.execute(
                "INSERT INTO participants (handle, kind, route, created_at)"
                " VALUES ('a', 'human', NULL, 't')"
            )
        assert conn.execute("SELECT count(*) FROM participants").fetchone()[0] == 0
        assert not conn.in_transaction
    finally:
        conn.close()


def test_an_existing_directory_and_file_are_made_private(tmp_path: Path) -> None:
    directory = tmp_path / "data"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    path = directory / "callboard.sqlite"
    path.touch(mode=0o644)
    path.chmod(0o644)
    open_store(path).close()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_failed_commit_rolls_back(tmp_path: Path) -> None:
    conn = open_store(tmp_path / "callboard.sqlite")
    try:
        with pytest.raises(sqlite3.IntegrityError), write(conn):
            conn.execute("PRAGMA defer_foreign_keys = ON")
            conn.execute(
                "INSERT INTO conversations (id, kind, created_by, created_at)"
                " VALUES ('dm:a:b', 'dm', 'nobody', 't')"
            )
        assert not conn.in_transaction
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_migration_applied_meanwhile_by_another_process_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    later = (*MIGRATIONS, ("ALTER TABLE participants ADD COLUMN note TEXT",))
    slow = open_store(path)
    fast = open_store(path)

    class Racing(tuple[tuple[str, ...], ...]):
        def __iter__(self) -> Iterator[tuple[str, ...]]:
            migrate(fast, later)
            return super().__iter__()

    try:
        migrate(slow, Racing(later))
        assert schema_version(slow) == len(MIGRATIONS) + 1
        columns = [row[1] for row in slow.execute("PRAGMA table_info(participants)")]
        assert columns.count("note") == 1
    finally:
        slow.close()
        fast.close()


def _busy() -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


class _Flaky:
    def __init__(self, failures: list[sqlite3.OperationalError]) -> None:
        self.failures = failures
        self.calls: list[str] = []

    def execute(self, sql: str, /) -> object:
        self.calls.append(sql)
        if self.failures:
            raise self.failures.pop(0)
        return None


def test_switching_to_wal_retries_while_another_opener_holds_the_lock() -> None:
    conn = _Flaky([_busy(), _busy()])
    naps: list[float] = []
    enable_wal(conn, now=lambda: 0.0, sleep=naps.append)
    assert conn.calls == ["PRAGMA journal_mode = WAL"] * 3
    assert naps == [WAL_RETRY_SECONDS, WAL_RETRY_SECONDS]


def test_switching_to_wal_gives_up_at_the_busy_deadline() -> None:
    clock = iter([0.0, BUSY_TIMEOUT_SECONDS])
    with pytest.raises(sqlite3.OperationalError):
        enable_wal(_Flaky([_busy()]), now=lambda: next(clock), sleep=lambda _: None)


def test_switching_to_wal_does_not_retry_other_errors() -> None:
    conn = _Flaky([sqlite3.OperationalError("disk I/O error")])
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        enable_wal(conn, now=lambda: 0.0, sleep=lambda _: None)
    assert len(conn.calls) == 1


def _run_after_each_open(
    monkeypatch: pytest.MonkeyPatch, path: Path, action: Callable[[], None]
) -> list[str]:
    real_open = os.open
    opened: list[str] = []

    def opening(
        name: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        fd = real_open(name, flags, mode, dir_fd=dir_fd)
        if name == path.name:
            opened.append(path.name)
            action()
        return fd

    monkeypatch.setattr(os, "open", opening)
    return opened


@pytest.fixture
def receiver_path(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "data" / "callboard.sqlite"
    open_store(path).close()
    return path


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_receiver_opens_when_the_last_connection_closes_during_the_sidecar_check(
    receiver_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    last = connect(receiver_path)
    last.execute("INSERT INTO meta (key, value) VALUES ('synthetic', 'kept')")
    sidecar = receiver_path.with_name(receiver_path.name + suffix)
    opened = _run_after_each_open(monkeypatch, sidecar, last.close)
    with closing(open_receiver_store(receiver_path)) as conn:
        rows = conn.execute("SELECT value FROM meta WHERE key = 'synthetic'").fetchall()
    assert [row["value"] for row in rows] == ["kept"]
    assert opened == [sidecar.name]


def test_receiver_opens_when_a_new_sidecar_replaces_the_removed_one(
    receiver_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connections = [connect(receiver_path)]
    connections[0].execute("INSERT INTO meta (key, value) VALUES ('synthetic', 'kept')")

    def turn_over() -> None:
        if len(connections) == 1:
            connections[0].close()
            connections.append(connect(receiver_path))
            connections[1].execute("UPDATE meta SET value = 'new' WHERE key = 'synthetic'")

    sidecar = receiver_path.with_name(receiver_path.name + "-wal")
    opened = _run_after_each_open(monkeypatch, sidecar, turn_over)
    with closing(open_receiver_store(receiver_path)) as conn:
        rows = conn.execute("SELECT value FROM meta WHERE key = 'synthetic'").fetchall()
    connections[1].close()
    assert [row["value"] for row in rows] == ["new"]
    assert opened == [sidecar.name] * 2


def test_receiver_refuses_an_untrusted_file_that_replaces_a_removed_sidecar(
    receiver_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sidecar = receiver_path.with_name(receiver_path.name + "-wal")
    sidecar.touch(0o600)

    def replace_once_with_shared_file() -> None:
        if stat.S_IMODE(sidecar.stat().st_mode) == 0o600:
            sidecar.unlink()
            sidecar.touch()
            sidecar.chmod(0o644)

    opened = _run_after_each_open(monkeypatch, sidecar, replace_once_with_shared_file)
    with pytest.raises(CallboardError, match=f"untrusted file '{sidecar.name}'"):
        open_receiver_store(receiver_path)
    assert opened == [sidecar.name] * 2


def test_receiver_stops_looking_when_the_sidecar_keeps_being_removed(
    receiver_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sidecar = receiver_path.with_name(receiver_path.name + "-wal")
    sidecar.touch(0o600)

    def turn_over() -> None:
        sidecar.unlink()
        sidecar.touch(0o600)

    opened = _run_after_each_open(monkeypatch, sidecar, turn_over)
    with pytest.raises(CallboardError, match=f"untrusted file '{sidecar.name}'"):
        open_receiver_store(receiver_path)
    assert opened == [sidecar.name] * SIDECAR_ATTEMPTS


def _share(path: Path) -> None:
    path.chmod(0o644)


def _link(path: Path) -> None:
    os.link(path, path.with_name("second-link"))


def _share_and_unlink(path: Path) -> None:
    path.chmod(0o644)
    path.unlink()


@pytest.mark.parametrize("tamper", [_share, _link, _share_and_unlink])
def test_receiver_refuses_an_untrusted_sidecar_at_the_first_look(
    receiver_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: Callable[[Path], None]
) -> None:
    sidecar = receiver_path.with_name(receiver_path.name + "-wal")
    sidecar.touch(0o600)
    opened = _run_after_each_open(monkeypatch, sidecar, lambda: tamper(sidecar))
    with pytest.raises(CallboardError, match=f"untrusted file '{sidecar.name}'"):
        open_receiver_store(receiver_path)
    assert opened == [sidecar.name]


def test_receiver_refuses_a_database_removed_during_its_check(
    receiver_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _run_after_each_open(monkeypatch, receiver_path, receiver_path.unlink)
    with pytest.raises(CallboardError, match=f"untrusted file '{receiver_path.name}'"):
        open_receiver_store(receiver_path)
    assert opened == [receiver_path.name]


def test_a_version_1_store_gains_the_lookup_indexes(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:1])
    with closing(open_store(path)) as conn:
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert schema_version(conn) == len(MIGRATIONS)
    assert {"receipts_recipient", "attachments_message"} <= indexes


def test_a_readonly_store_refuses_writes_and_keeps_the_busy_timeout(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    open_store(path).close()
    conn = open_readonly(path, busy_timeout=1.0)
    assert conn is not None
    with closing(conn):
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1000
        with pytest.raises(sqlite3.OperationalError, match=r"readonly|query_only"):
            conn.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")


def test_a_store_path_that_cannot_be_opened_is_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    path.mkdir()
    with pytest.raises(CallboardError) as caught:
        open_readonly(path)
    assert caught.value.code == "store_unavailable"
    assert str(caught.value).startswith(f"cannot open store {path}: ")


def test_a_failed_read_ends_its_transaction(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    open_store(path).close()
    conn = open_readonly(path)
    assert conn is not None
    with closing(conn):
        with pytest.raises(KeyError), read_transaction(conn):
            conn.execute("SELECT count(*) FROM participants").fetchone()
            raise KeyError("stop")
        assert conn.in_transaction is False


def test_groups_from_before_open_groups_migrate_as_closed(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:2])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'agent', 't')"
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', 't')"
        )
    with closing(open_store(path)) as conn:
        found = conn.execute("SELECT id, open FROM conversations").fetchall()
        assert [tuple(row) for row in found] == [("group:ops", 0)]


def test_pruning_rechecks_handles_after_concurrent_activity(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(open_store(path)) as conn, closing(open_store(path)) as other:
        join_participant(conn, "touched", "agent", None, CLOCK)
        join_participant(conn, "rejoined", "agent", None, CLOCK)
        join_participant(conn, "gone", "agent", None, CLOCK)
        candidates = prune_candidates(conn, CLOCK)
        assert [candidate.handle for candidate in candidates] == ["gone", "rejoined", "touched"]
        assert record_agent_activity(other, "touched", NEXT_WEEK)
        join_participant(other, "rejoined", "agent", None, NEXT_WEEK)
        assert [
            candidate.handle for candidate in prune_participants(conn, candidates, NEXT_WEEK)
        ] == ["gone"]


def test_pruning_rolls_back_the_sweep_when_a_later_update_fails(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        join_participant(conn, "first", "agent", None, CLOCK)
        join_participant(conn, "second", "agent", None, CLOCK)
        conn.execute(
            "CREATE TEMP TRIGGER refuse_prune BEFORE UPDATE OF pruned_at ON participants"
            " WHEN NEW.handle = 'second' BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
        candidates = prune_candidates(conn, CLOCK)
        with pytest.raises(sqlite3.IntegrityError, match="test failure"):
            prune_participants(conn, candidates, NEXT_WEEK)
        assert [candidate.handle for candidate in prune_candidates(conn, CLOCK)] == [
            "first",
            "second",
        ]


def test_store_pins_the_first_machine_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(open_store(path)) as conn:
        pin_machine(conn, "laptop")
    with closing(open_store(path)) as conn:
        pin_machine(conn, "laptop")
        with pytest.raises(CallboardError, match="pinned to 'laptop'") as caught:
            pin_machine(conn, "studio")
        assert caught.value.code == "invalid_config"
        replace_peer_snapshot(conn, "studio", (RosterEntry("alex", "agent"),), "t")
        assert peer_snapshot(conn, "studio").roster == (RosterEntry("alex", "agent"),)


def test_checking_the_machine_pin_can_read_during_another_write(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(open_store(path)) as conn, closing(open_store(path)) as writer:
        pin_machine(conn, "laptop")
        conn.execute("PRAGMA busy_timeout = 0")
        with write(writer):
            pin_machine(conn, "laptop")
            with pytest.raises(CallboardError, match="pinned to 'laptop'"):
                pin_machine(conn, "studio")


def test_snapshots_lie_in_distinct_namespaces_and_preserve_historic_shadows(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        pin_machine(conn, "laptop")
        join_participant(conn, "alex", "agent", "alex-route", "joined")
        join_participant(conn, "lee", "human", None, "joined")
        first = RosterEntry("alex", "agent")
        second = RosterEntry("alex", "human")
        replace_peer_snapshot(conn, "studio", (first,), "first")
        replace_peer_snapshot(conn, "office", (second,), "second")
        assert addressable_participant(conn, "studio/alex") == Participant(
            "studio/alex", "agent", None, "first"
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at)"
            " VALUES ('dm:lee:studio/alex', 'dm', 'studio/alex', 't')"
        )
        replace_peer_snapshot(conn, "studio", (), "third")
        assert export_local_roster(conn) == (first, RosterEntry("lee", "human"))
        studio = peer_snapshot(conn, "studio")
        office = peer_snapshot(conn, "office")
        assert (studio.last_refresh, studio.roster) == ("third", ())
        assert (office.last_refresh, office.roster) == ("second", (second,))
        assert participant(conn, "studio/alex") == Participant(
            "studio/alex", "agent", None, "first"
        )
        assert addressable_participant(conn, "studio/alex") is None
        assert participant(conn, "office/alex") == Participant(
            "office/alex", "human", None, "second"
        )
        assert participant(conn, "alex") == Participant("alex", "agent", "alex-route", "joined")


def test_refresh_collects_only_unlisted_shadows_without_references(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        pin_machine(conn, "laptop")
        retained = ("audience", "creator", "former", "member", "mention", "recipient", "sender")
        roster = tuple(RosterEntry(handle, "agent") for handle in (*retained, "unused"))
        replace_peer_snapshot(conn, "studio", roster, "first")
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'studio/creator', 't')"
        )
        conn.execute(
            "INSERT INTO members (conversation_id, handle, role, joined_at)"
            " VALUES ('group:ops', 'studio/member', 'member', 't')"
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000001', 'group:ops', 'studio/sender', 'hello', 't')"
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping, ping_state)"
            " VALUES ('cb_000000000001', 'studio/recipient', 'idle', 'pending')"
        )
        conn.execute(
            "INSERT INTO mentions (message_id, handle) VALUES ('cb_000000000001', 'studio/mention')"
        )
        conn.execute(
            "INSERT INTO group_instances (id, conversation_id, home, name, version, shared, remote_open)"
            " VALUES ('ops-id', 'group:ops', 'laptop', 'ops', 1, 1, 0)"
        )
        conn.execute(
            "INSERT INTO group_memberships (instance_id, handle, revision, active)"
            " VALUES ('ops-id', 'studio/former', 1, 0)"
        )
        conn.execute(
            "INSERT INTO group_posts (message_id, instance_id, position)"
            " VALUES ('cb_000000000001', 'ops-id', 2)"
        )
        conn.execute(
            "INSERT INTO group_audience (message_id, handle, revision)"
            " VALUES ('cb_000000000001', 'studio/audience', 1)"
        )

        current = (RosterEntry("alex", "human"),)
        replace_peer_snapshot(conn, "studio", current, "second")
        assert peer_snapshot(conn, "studio").roster == current
        rows = conn.execute("SELECT handle FROM participants ORDER BY handle")
        assert [row["handle"] for row in rows] == [f"studio/{h}" for h in ("alex", *retained)]


def test_snapshot_write_rolls_back_if_listing_fails(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        pin_machine(conn, "laptop")
        alex = RosterEntry("alex", "agent")
        replace_peer_snapshot(conn, "studio", (alex,), "first")
        original = peer_snapshot(conn, "studio")
        conn.execute(
            "CREATE TRIGGER reject_new_roster BEFORE INSERT ON peer_roster "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
            replace_peer_snapshot(conn, "studio", (RosterEntry("lee", "human"),), "second")
        assert peer_snapshot(conn, "studio") == original
        assert participant(conn, "studio/lee") is None


def test_unchanged_roster_refresh_only_writes_the_new_timestamp(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        pin_machine(conn, "laptop")
        roster = (RosterEntry("alex", "agent"), RosterEntry("lee", "human"))
        replace_peer_snapshot(conn, "studio", roster, "first")

        prior_changes = conn.total_changes
        replace_peer_snapshot(conn, "studio", tuple(reversed(roster)), "second")
        snapshot = peer_snapshot(conn, "studio")
        assert (snapshot.last_refresh, snapshot.roster) == ("second", roster)
        assert conn.total_changes - prior_changes == 1


def test_a_transitive_roster_entry_does_not_replace_the_snapshot(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        pin_machine(conn, "laptop")
        alex = RosterEntry("alex", "agent")
        replace_peer_snapshot(conn, "studio", (alex,), "first")
        with pytest.raises(CallboardError, match="invalid peer roster"):
            replace_peer_snapshot(conn, "studio", (RosterEntry("office/alex", "agent"),), "second")
        studio = peer_snapshot(conn, "studio")
        assert (studio.last_refresh, studio.roster) == ("first", (alex,))


def test_a_peer_roster_cannot_claim_the_local_namespace(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        pin_machine(conn, "laptop")
        local = RosterEntry("alex", "human")
        join_participant(conn, local.handle, local.kind, None, "t")
        with pytest.raises(CallboardError, match="distinct pinned local machine"):
            replace_peer_snapshot(conn, "laptop", (RosterEntry("alex", "agent"),), "t")
        assert export_local_roster(conn) == (local,)


def test_a_shadow_cannot_be_given_a_local_route(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        pin_machine(conn, "laptop")
        replace_peer_snapshot(conn, "studio", (RosterEntry("alex", "agent"),), "t")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute("UPDATE participants SET route = 'enki' WHERE handle = 'studio/alex'")
        assert participant(conn, "studio/alex") == Participant("studio/alex", "agent", None, "t")


def test_pruning_updates_the_exported_roster_without_pruning_peer_shadows(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        join_participant(conn, "alex", "agent", "alex-route", CLOCK)
        join_participant(conn, "reader", "human", None, CLOCK)
        pin_machine(conn, "laptop")
        replace_peer_snapshot(conn, "studio", (RosterEntry("alex", "agent"),), CLOCK)
        before = local_roster_revision(conn)

        [candidate] = prune_candidates(conn, NEXT_WEEK)
        assert candidate.handle == "alex"
        assert prune_participants(conn, [candidate], NEXT_WEEK) == [candidate]
        assert export_local_roster(conn) == (RosterEntry("reader", "human"),)
        [member] = participants(conn)
        assert member.handle == "reader"
        pruned = local_roster_revision(conn)
        assert pruned != before
        assert addressable_participant(conn, "studio/alex") == Participant(
            "studio/alex", "agent", None, CLOCK
        )

        join_participant(conn, "alex", "agent", "alex-route", NEXT_WEEK)
        assert export_local_roster(conn) == (
            RosterEntry("alex", "agent"),
            RosterEntry("reader", "human"),
        )
        assert local_roster_revision(conn) != pruned


def _legacy_rows(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'agent', ?)", (CLOCK,)
    )
    conn.execute(
        "INSERT INTO conversations (id, kind, name, created_by, created_at, open, subject_flagged)"
        " VALUES ('group:ops', 'group', 'ops', 'enki', ?, 1, 1)",
        (CLOCK,),
    )
    conn.execute(
        "INSERT INTO messages (id, conversation_id, sender, body, created_at, flagged)"
        " VALUES ('cb_000000000001', 'group:ops', 'enki', 'hello', ?, 1)",
        (CLOCK,),
    )


@pytest.mark.parametrize(
    "migrations",
    [MIGRATIONS[:15], (*MIGRATIONS[:3], MIGRATIONS[4])],
    ids=["v15", "screening-only-v4"],
)
def test_archive_migration_keeps_flags_and_starts_every_conversation_active(
    tmp_path: Path, migrations: tuple[tuple[str, ...], ...]
) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, migrations)
        _legacy_rows(conn)
    with closing(open_store(path)) as conn:
        assert schema_version(conn) == len(MIGRATIONS)
        found = conn.execute(
            "SELECT id, open, subject_flagged, archived FROM conversations"
        ).fetchall()
        flagged = conn.execute("SELECT id, flagged FROM messages").fetchall()
    assert [tuple(row) for row in found] == [("group:ops", 1, 1, 0)]
    assert [tuple(row) for row in flagged] == [("cb_000000000001", 1)]


def test_a_version_4_store_gains_the_archive_column_after_screening(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:4])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'agent', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at, open)"
            " VALUES ('dm:enki:enki', 'dm', 'enki', ?, 1)",
            (CLOCK,),
        )
        before = conn.execute("SELECT * FROM conversations").fetchone()
        participants_before = conn.execute("SELECT * FROM participants").fetchall()
    with closing(open_store(path)) as conn:
        found = conn.execute(
            "SELECT id, open, subject_flagged, archived FROM conversations"
        ).fetchall()
        after = conn.execute("SELECT * FROM conversations").fetchone()
        participants_after = conn.execute("SELECT * FROM participants").fetchall()
        assert schema_version(conn) == len(MIGRATIONS)
        assert has_screening_audit(conn)
    assert [tuple(row) for row in found] == [("dm:enki:enki", 1, 0, 0)]
    assert tuple(after)[: len(before)] == tuple(before)
    assert [tuple(row)[: len(participants_before[0])] for row in participants_after] == [
        tuple(row) for row in participants_before
    ]


def test_the_archive_flag_is_only_zero_or_one(tmp_path: Path) -> None:
    with closing(open_store(tmp_path / "callboard.sqlite")) as conn:
        _legacy_rows(conn)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE conversations SET archived = 2")


V16_ROWS = (
    "SELECT * FROM participants ORDER BY handle",
    "SELECT * FROM conversations ORDER BY id",
    "SELECT * FROM members ORDER BY conversation_id, handle",
    (
        "SELECT seq, id, conversation_id, sender, body, parent_id, created_at, flagged"
        " FROM messages ORDER BY seq"
    ),
    "SELECT * FROM receipts ORDER BY message_id, recipient",
    "SELECT * FROM mentions ORDER BY message_id, handle",
)


def _dump(conn: sqlite3.Connection) -> list[list[tuple[object, ...]]]:
    return [[tuple(row) for row in conn.execute(sql)] for sql in V16_ROWS]


def _populated_v16(path: Path) -> list[list[tuple[object, ...]]]:
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:16])
        _legacy_rows(conn)
        conn.execute(
            "INSERT INTO members (conversation_id, handle, role, joined_at)"
            " VALUES ('group:ops', 'enki', 'member', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO receipts (message_id, recipient, ping) VALUES ('cb_000000000001', 'enki',"
            " 'idle')"
        )
        conn.execute("INSERT INTO mentions (message_id, handle) VALUES ('cb_000000000001', 'enki')")
        return _dump(conn)


def test_a_version_16_store_gains_descriptions_attention_and_aliases(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    before = _populated_v16(path)
    with closing(open_store(path)) as conn:
        after = _dump(conn)
        migrate(conn)
        assert schema_version(conn) == len(MIGRATIONS)
        assert has_aliases(conn)
        added = conn.execute(
            "SELECT c.description, m.attention FROM conversations c"
            " JOIN members m ON m.conversation_id = c.id"
        ).fetchall()
        assert [tuple(row) for row in added] == [(None, None)]
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
    assert {"messages_parent", "conversation_aliases_target"} <= indexes
    assert [
        [row[: len(old[0])] for row in new] for old, new in zip(before, after, strict=True)
    ] == (before)


def test_a_version_17_store_gains_the_away_table_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:17])
        _legacy_rows(conn)
        before = _dump(conn)
    with closing(open_store(path)) as conn:
        assert schema_version(conn) == len(MIGRATIONS)
        assert conn.execute("SELECT count(*) FROM away").fetchone()[0] == 0
        assert _dump(conn) == before


def test_a_version_18_store_keeps_its_replies_in_the_main_stream(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:18])
        _legacy_rows(conn)
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, parent_id, created_at)"
            " VALUES ('cb_000000000002', 'group:ops', 'enki', 'reply', 'cb_000000000001', ?)",
            (CLOCK,),
        )
    with closing(open_store(path)) as conn:
        assert schema_version(conn) == len(MIGRATIONS)
        found = conn.execute("SELECT id, thread_id FROM messages ORDER BY seq")
        assert [tuple(row) for row in found] == [
            ("cb_000000000001", None),
            ("cb_000000000002", None),
        ]


def test_a_version_22_store_gains_metadata_revision_without_queueing_anything(
    tmp_path: Path,
) -> None:
    path = tmp_path / "callboard.sqlite"
    instance_id = "0123456789abcdef0123456789abcdef"
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:22])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'agent', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at, description)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', ?, 'operations')",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO group_instances"
            " (id, conversation_id, home, name, version, shared, remote_open)"
            " VALUES (?, 'group:ops', 'laptop', 'ops', 1, 1, 1)",
            (instance_id,),
        )
    with closing(open_store(path)) as conn:
        assert schema_version(conn) == len(MIGRATIONS)
        group = group_by_id(conn, instance_id)
        assert group is not None
        assert (
            group.conversation_id,
            group.shared,
            group.remote_open,
            group.metadata_revision,
        ) == (
            "group:ops",
            True,
            True,
            0,
        )
        assert (
            conn.execute("SELECT description FROM conversations WHERE id = 'group:ops'").fetchone()[
                0
            ]
            == "operations"
        )
        assert conn.execute("SELECT count(*) FROM federation_outbox").fetchone()[0] == 0
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert {"federation_pending_metadata", "federation_pending_edit"} <= indexes
        metadata_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM federation_outbox"
                " WHERE peer = 'studio' AND operation = 'group_metadata'"
                " AND json_extract(payload, '$.group.id') = ?",
                (instance_id,),
            )
        )
        assert "federation_pending_metadata" in metadata_plan
        edit_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM federation_outbox AS earlier"
                " WHERE earlier.peer = 'studio' AND earlier.operation = 'group_edit'"
                " AND json_extract(earlier.payload, '$.group.id') = ?"
                " AND earlier.seq < 10",
                (instance_id,),
            )
        )
        assert "federation_pending_edit" in edit_plan
        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        try:
            next_work(conn, "studio", ())
        finally:
            conn.set_trace_callback(None)
        (next_work_sql,) = [sql for sql in traced if "FROM federation_outbox AS q" in sql]
        next_work_plan = "\n".join(
            str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {next_work_sql}")
        )
        assert next_work_plan.count("federation_pending_membership") == 2
        assert "federation_pending_edit" in next_work_plan
        assert bump_metadata_revision(conn, group) == 1
        set_metadata_revision(conn, group, 4)
        updated = group_by_id(conn, instance_id)
        assert updated is not None and updated.metadata_revision == 4
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            set_metadata_revision(conn, group, -1)
        with pytest.raises(CallboardError) as caught:
            migrate(conn, MIGRATIONS[:22])
        assert caught.value.code == "schema_too_new"


def test_a_version_16_store_read_only_resolves_ids_to_themselves(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    _populated_v16(path)
    conn = open_readonly(path)
    assert conn is not None
    with closing(conn):
        assert not has_aliases(conn)
        assert [canonical_id(conn, ref) for ref in ("group:ops", "group:gone")] == [
            "group:ops",
            "group:gone",
        ]
        assert aliases_of(conn, ["group:ops"]) == {"group:ops": ()}
        found = conversation(conn, "group:ops")
    assert found is not None
    assert (found.id, found.description) == ("group:ops", None)


def test_attention_is_only_a_known_level(tmp_path: Path) -> None:
    path = tmp_path / "callboard.sqlite"
    _populated_v16(path)
    with closing(open_store(path)) as conn:
        conn.execute("UPDATE members SET attention = 'mute'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE members SET attention = 'loud'")


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_redaction_scan_decodes_sqlite_text_encoding(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "synthetic.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute(f"PRAGMA encoding = '{encoding}'")
        migrate(conn)
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        for ident, body in (("target", "synthetic canary"), ("other", "prefix synthetic canary")):
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES (?, 'dm:alice:alice', 'alice', ?, ?)",
                (ident, body, CLOCK),
            )
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload) VALUES ('peer', 'group_event', ?)",
            (json.dumps({"body": "synthetic canary"}),),
        )
        assert redaction_scan(conn, "target", "synthetic canary") == (1, 1, False)


def test_redaction_uses_full_synchronous_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(open_store(tmp_path / "synthetic.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES ('dm:alice:alice', 'dm', 'alice', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES ('target', 'dm:alice:alice', 'alice', 'synthetic', ?)",
            (CLOCK,),
        )
        before = conn.execute("PRAGMA synchronous").fetchone()[0]
        observed: list[int] = []
        original_write = store.write

        @contextmanager
        def observe_write(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
            observed.append(connection.execute("PRAGMA synchronous").fetchone()[0])
            with original_write(connection) as transaction:
                yield transaction

        monkeypatch.setattr(store, "write", observe_write)
        redact_message(conn, "target", CLOCK)
        assert observed == [2]
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == before
        assert (
            conn.execute("SELECT body FROM messages WHERE id = 'target'").fetchone()[0]
            == "[redacted]"
        )


def test_redaction_scan_prioritizes_conversation_then_recent_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(open_store(tmp_path / "synthetic.sqlite")) as conn:
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
            (CLOCK,),
        )
        for conversation_id in ("same", "other"):
            conn.execute(
                "INSERT INTO conversations (id, kind, created_by, created_at) VALUES (?, 'dm', 'alice', ?)",
                (conversation_id, CLOCK),
            )
        for ident, conversation_id, body in (
            ("target", "same", "synthetic canary"),
            ("same-copy", "same", "synthetic canary"),
            ("older-other", "other", "harmless"),
            ("newer-other", "other", "synthetic canary"),
        ):
            conn.execute(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES (?, ?, 'alice', ?, ?)",
                (ident, conversation_id, body, CLOCK),
            )
        monkeypatch.setattr(store, "REDACTION_SCAN_LIMIT", 2)
        assert redaction_scan(conn, "target", "synthetic canary") == (2, 0, True)


def seed_scan_messages(conn: sqlite3.Connection, layout: str) -> None:
    conn.execute(
        "INSERT INTO participants (handle, kind, created_at) VALUES ('alice', 'human', ?)",
        (CLOCK,),
    )
    for conversation_id in ("same", "other", "third"):
        conn.execute(
            "INSERT INTO conversations (id, kind, created_by, created_at) VALUES (?, 'dm', 'alice', ?)",
            (conversation_id, CLOCK),
        )
    conversations = {"t": "same", "s": "same", "o": "other", "x": "third"}
    for index, mark in enumerate(layout):
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at) VALUES (?, ?, 'alice', ?, ?)",
            (
                "target" if mark == "T" else f"message-{index}",
                conversations[mark.lower()],
                "synthetic canary" if mark.isupper() else "harmless",
                CLOCK,
            ),
        )


# Oldest first: T is the target, s its conversation, o and x two others; uppercase holds the canary.
@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        pytest.param("T", (0, 0, False), id="target-only"),
        pytest.param("Ts", (0, 0, False), id="far-below-limit"),
        pytest.param("Tss", (0, 0, False), id="same-half-of-limit"),
        pytest.param("TSSSS", (4, 0, False), id="same-exactly-limit"),
        pytest.param("SSSST", (4, 0, False), id="same-exactly-limit-target-newest"),
        pytest.param("TOOOO", (4, 0, False), id="elsewhere-exactly-limit"),
        pytest.param("OOOOT", (4, 0, False), id="elsewhere-exactly-limit-target-newest"),
        pytest.param("OTsss", (1, 0, False), id="older-match-behind-newer-same"),
        pytest.param("OsTxS", (2, 0, False), id="interleaved-exactly-limit"),
        pytest.param("TSssss", (0, 0, True), id="same-over-limit-drops-oldest"),
        pytest.param("TOoooo", (0, 0, True), id="elsewhere-over-limit-drops-oldest"),
        pytest.param("OTssss", (0, 0, True), id="same-fills-limit-match-elsewhere"),
        pytest.param("OXTsss", (1, 0, True), id="one-slot-left-for-elsewhere"),
        pytest.param("SToXoxOs", (2, 0, True), id="interleaved-over-limit"),
        pytest.param("SSTOoooo", (2, 0, True), id="older-same-before-newer-elsewhere"),
    ],
)
def test_redaction_scan_spends_row_limit_once_per_distinct_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str, expected: tuple[int, int, bool]
) -> None:
    with closing(open_store(tmp_path / "synthetic.sqlite")) as conn:
        seed_scan_messages(conn, layout)
        conn.execute("PRAGMA query_only = ON")
        monkeypatch.setattr(store, "REDACTION_SCAN_LIMIT", 4)
        assert redaction_scan(conn, "target", "synthetic canary") == expected


@pytest.mark.parametrize(
    ("payloads", "spare_bytes", "expected"),
    [
        pytest.param(2, 0, (2, 2, False), id="both-row-limits-and-bytes-exact"),
        pytest.param(3, 100, (2, 2, True), id="outbox-over-its-own-row-limit"),
        pytest.param(2, -1, (2, 1, True), id="one-byte-short"),
    ],
)
def test_redaction_scan_keeps_outbox_and_byte_limits_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payloads: int,
    spare_bytes: int,
    expected: tuple[int, int, bool],
) -> None:
    payload = json.dumps({"body": "synthetic canary"})
    with closing(open_store(tmp_path / "synthetic.sqlite")) as conn:
        seed_scan_messages(conn, "TSO")
        conn.executemany(
            "INSERT INTO federation_outbox (peer, operation, payload) VALUES ('peer', 'group_event', ?)",
            [(payload,)] * payloads,
        )
        conn.execute("PRAGMA query_only = ON")
        monkeypatch.setattr(store, "REDACTION_SCAN_LIMIT", 2)
        monkeypatch.setattr(
            store,
            "REDACTION_SCAN_BYTES",
            2 * len("synthetic canary") + 2 * len(payload) + spare_bytes,
        )
        assert redaction_scan(conn, "target", "synthetic canary") == expected


def test_prune_candidates_and_participants_guard_shared_audience_and_invitation_states(
    tmp_path: Path,
) -> None:
    with closing(open_store(tmp_path / "prune.sqlite")) as conn:
        with store.write(conn):
            for handle in (
                "admitted",
                "legacy-member",
                "unadmitted",
                "inv-pending",
                "inv-sending",
                "inv-sent",
                "inv-confirmed",
                "inv-read-state",
                "inv-failed",
                "inv-already-read",
                "late-unread",
                "stale",
            ):
                conn.execute(
                    "INSERT INTO participants (handle, kind, route, created_at, last_active_at)"
                    " VALUES (?, 'agent', ?, ?, ?)",
                    (handle, f"r-{handle}", CLOCK, CLOCK),
                )
            conn.execute(
                "INSERT INTO conversations (id, kind, name, created_by, created_at)"
                " VALUES ('group:home/ops', 'group', 'ops', 'admitted', ?)",
                (CLOCK,),
            )
            conn.execute(
                "INSERT INTO group_instances"
                " (id, conversation_id, home, name, version, shared, remote_open, legacy_through)"
                " VALUES ('gi_1', 'group:home/ops', 'home', 'ops', 1, 1, 0, 1)"
            )
            conn.executemany(
                "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
                " VALUES (?, 'group:home/ops', 'admitted', 'post', ?)",
                [("cb_1", CLOCK), ("cb_2", CLOCK)],
            )
            conn.executemany(
                "INSERT INTO group_posts (message_id, instance_id, position) VALUES (?, 'gi_1', ?)",
                [("cb_1", 1), ("cb_2", 2)],
            )
            conn.execute(
                "INSERT INTO group_legacy_members (instance_id, handle, revision)"
                " VALUES ('gi_1', 'legacy-member', 1)"
            )
            conn.execute(
                "INSERT INTO group_audience (message_id, handle, revision)"
                " VALUES ('cb_2', 'admitted', 1)"
            )
            conn.executemany(
                "INSERT INTO receipts (message_id, recipient, ping, ping_state, inline, read_at)"
                " VALUES (?, ?, 'none', NULL, 0, NULL)",
                [
                    ("cb_1", "legacy-member"),
                    ("cb_2", "admitted"),
                    ("cb_2", "unadmitted"),
                ],
            )
            conn.executemany(
                "INSERT INTO invitations"
                " (id, sender, session_id, recipient, body, created_at, ping_state, read_at)"
                " VALUES (?, 'admitted', 's', ?, 'invite', ?, ?, ?)",
                [
                    ("ci_1", "inv-pending", CLOCK, "pending", None),
                    ("ci_2", "inv-sending", CLOCK, "sending", None),
                    ("ci_3", "inv-sent", CLOCK, "sent", None),
                    ("ci_4", "inv-confirmed", CLOCK, "confirmed", None),
                    ("ci_5", "inv-read-state", CLOCK, "read", None),
                    ("ci_6", "inv-failed", CLOCK, "failed", None),
                    ("ci_7", "inv-already-read", CLOCK, "confirmed", CLOCK),
                ],
            )

        candidates = store.prune_candidates(conn, CLOCK)
        assert [c.handle for c in candidates] == [
            "inv-already-read",
            "inv-failed",
            "late-unread",
            "stale",
            "unadmitted",
        ]

        with store.write(conn):
            conn.execute(
                "INSERT INTO invitations"
                " (id, sender, session_id, recipient, body, created_at, ping_state, read_at)"
                " VALUES ('ci_late', 'admitted', 's', 'late-unread', 'late', ?, 'pending', NULL)",
                (CLOCK,),
            )

        pruned = store.prune_participants(conn, candidates, "2026-11-21T09:00:00Z")
        assert [c.handle for c in pruned] == [
            "inv-already-read",
            "inv-failed",
            "stale",
            "unadmitted",
        ]
