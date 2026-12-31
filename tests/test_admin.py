import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard.cli import main
from callboard.models import ADMIN_BODY_LIMIT, ADMIN_STATUS_LIMIT
from callboard.observe import MAX_BODY_BYTES, MAX_DELIVERIES
from callboard.observe import page as observe_page
from callboard.paths import config_path, store_path
from callboard.store import MIGRATIONS, connect, migrate, open_readonly, schema_version
from helpers import CLOCK, Callboard, FakeBellhop, chat_scenario, load_golden, rows, seed


@pytest.fixture
def scenario(cb: Callboard, ringing: FakeBellhop) -> None:
    chat_scenario(cb)


def store() -> str:
    return str(store_path(os.environ))


def golden(name: str) -> object:
    expected = load_golden(name)
    assert isinstance(expected, dict)
    return {**expected, "store": store()}


def summaries(cb: Callboard) -> list[dict[str, Any]]:
    result = cb("admin", "conversations", "--json")
    assert (result.code, result.err) == (0, "")
    conversations: list[dict[str, Any]] = result.json()["conversations"]
    return conversations


def page(cb: Callboard, *argv: str) -> dict[str, Any]:
    result = cb("admin", "history", *argv, "--json")
    assert (result.code, result.err) == (0, "")
    return result.json()


@pytest.mark.usefixtures("scenario")
def test_conversations_json_matches_the_golden(cb: Callboard) -> None:
    assert cb("admin", "conversations", "--json").json() == golden("admin-conversations.json")


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        pytest.param((), (False, False), id="closed"),
        pytest.param(("--open",), (True, False), id="local"),
        pytest.param(("--remote-open",), (False, True), id="paired machines"),
        pytest.param(("--open", "--remote-open"), (True, True), id="both"),
    ],
)
@pytest.mark.usefixtures("scenario")
def test_group_summaries_say_who_may_join(
    cb: Callboard, flags: tuple[str, ...], expected: tuple[bool, bool]
) -> None:
    config = config_path(os.environ)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('[federation]\nmachine = "laptop"\n', encoding="utf-8")
    created = cb("--as", "enki", "group", "create", "crew", "--members", "nanna", *flags)
    assert (created.code, created.err) == (0, "")
    listed = next(item for item in summaries(cb) if item["id"] == "group:crew")
    shown = page(cb, "group:crew")["conversation"]
    info = cb("--as", "enki", "group", "info", "crew", "--json").json()["group"]
    assert (listed["open"], listed["remote_open"]) == expected
    assert (shown["open"], shown["remote_open"]) == expected
    assert listed["open"] == info["open"]


@pytest.mark.usefixtures("scenario")
def test_only_groups_carry_joining_fields(cb: Callboard) -> None:
    mail = ("mail", "send", "--to", "nanna", "--subject", "plan", "draft")
    assert cb("--as", "enki", *mail).code == 0
    joining = {"open", "remote_open"}
    assert {item["kind"]: joining & item.keys() for item in summaries(cb)} == {
        "group": joining,
        "dm": set(),
        "mail": set(),
    }


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        pytest.param(2, (None, None), id="before open groups"),
        pytest.param(3, (True, None), id="open groups"),
        pytest.param(9, (True, None), id="last before shared groups"),
        pytest.param(10, (True, False), id="shared groups"),
    ],
)
def test_joining_an_older_store_does_not_record_is_null(
    cb: Callboard, version: int, expected: tuple[bool | None, bool | None]
) -> None:
    path = Path(store())
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:version])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'human', ?)",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', ?)",
            (CLOCK,),
        )
        conn.execute("INSERT INTO members VALUES ('group:ops', 'enki', 'member', ?)", (CLOCK,))
        if version >= 3:
            conn.execute("UPDATE conversations SET open = 1")
    (ops,) = summaries(cb)
    assert (ops["open"], ops["remote_open"]) == expected


@pytest.mark.usefixtures("scenario")
def test_conversations_are_ordered_by_latest_message_with_empty_ones_last(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "quiet", "--members", "nanna").code == 0
    assert cb("--as", "nanna", "dm", "enki", "back on it").code == 0
    assert [item["id"] for item in summaries(cb)] == ["dm:enki:nanna", "group:ops", "group:quiet"]


@pytest.mark.usefixtures("scenario")
def test_conversations_follow_membership_and_new_messages(cb: Callboard) -> None:
    seed(("utu", None))
    assert cb("--as", "enki", "group", "add", "ops", "utu").code == 0
    assert cb("--as", "utu", "group", "send", "ops", "hello all").code == 0
    ops = next(item for item in summaries(cb) if item["id"] == "group:ops")
    assert (ops["members"], ops["messages"], ops["first_seq"]) == (
        ["enki", "nanna", "niels", "utu"],
        3,
        2,
    )
    assert ops["last"] == {
        "seq": 4,
        "id": "cb_000000000004",
        "sender": "utu",
        "created_at": "2026-11-14T09:00:00Z",
        "preview": "hello all",
    }


def test_a_missing_store_lists_nothing_and_creates_nothing(cb: Callboard) -> None:
    result = cb("admin", "conversations", "--json")
    assert (result.code, result.err) == (0, "")
    assert result.json() == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "store": store(),
        "cursor": 0,
        "conversations": [],
    }
    assert cb("admin", "conversations") == (0, "no conversations\n", "")
    assert cb("admin", "audit") == (0, "no screening events\n", "")
    assert Path(store()).exists() is False


def test_an_empty_store_file_counts_as_missing(cb: Callboard) -> None:
    Path(store()).parent.mkdir(parents=True)
    Path(store()).touch()
    assert summaries(cb) == []
    assert Path(store()).read_bytes() == b""


@pytest.mark.usefixtures("scenario")
def test_reading_leaves_the_store_file_untouched(cb: Callboard) -> None:
    path = Path(store())
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert cb("admin", "conversations", "--json").code == 0
    assert cb("admin", "history", "group:ops", "--json").code == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_admin_reads_a_legacy_store_without_migrating_it(cb: Callboard) -> None:
    path = Path(store())
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        migrate(conn, MIGRATIONS[:3])
        conn.execute("INSERT INTO participants VALUES ('enki', 'human', NULL, ?)", (CLOCK,))
        conn.execute(
            "INSERT INTO conversations VALUES ('group:ops', 'group', 'ops', NULL, NULL, 'enki', ?, 0)",
            (CLOCK,),
        )
        conn.execute("INSERT INTO members VALUES ('group:ops', 'enki', 'member', ?)", (CLOCK,))
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_legacy', 'group:ops', 'enki', 'saved before federation', ?)",
            (CLOCK,),
        )
    before = path.read_bytes()
    (ops,) = summaries(cb)
    assert (ops["id"], ops["first_seq"], ops["last"]["preview"]) == (
        "group:ops",
        1,
        "saved before federation",
    )
    (legacy,) = page(cb, "group:ops")["messages"]
    assert (legacy["id"], legacy["seq"], legacy["sender"]) == ("cb_legacy", 1, "enki")
    assert path.read_bytes() == before
    assert rows("SELECT value FROM meta WHERE key = 'schema_version'") == [("3",)]


@pytest.mark.usefixtures("scenario")
@pytest.mark.parametrize(
    "command",
    [
        ("audit",),
        ("conversations",),
        ("history", "group:ops"),
        ("message-status", "group:ops", "cb_000000000001"),
        ("watch",),
    ],
)
def test_a_newer_store_schema_is_refused(cb: Callboard, command: tuple[str, ...]) -> None:
    newer = str(len(MIGRATIONS) + 1)
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (newer,))
    result = cb("admin", *command, "--json")
    assert result.code == 1
    assert result.json()["error"] == {
        "code": "schema_too_new",
        "message": f"store schema version {newer} is newer than this callboard supports"
        f" ({len(MIGRATIONS)}); upgrade callboard",
    }


def test_an_unreadable_store_is_unavailable(cb: Callboard) -> None:
    Path(store()).parent.mkdir(parents=True)
    Path(store()).write_bytes(b"not a database, just some bytes that are long enough" * 20)
    result = cb("admin", "conversations", "--json")
    assert result.code == 1
    assert result.json()["error"]["code"] == "store_unavailable"
    assert result.json()["error"]["message"].startswith(f"cannot read store {store()}: ")


@pytest.mark.usefixtures("scenario")
def test_the_cursor_keeps_the_highest_seq_after_a_group_is_dropped(cb: Callboard) -> None:
    steps = [
        ("--as", "enki", "group", "create", "brief", "--members", "nanna"),
        ("--as", "enki", "group", "send", "brief", "soon gone"),
        ("--as", "enki", "group", "remove", "brief", "nanna"),
        ("--as", "enki", "group", "remove", "brief", "enki"),
    ]
    assert [cb(*step).code for step in steps] == [0] * len(steps)
    result = cb("admin", "conversations", "--json").json()
    assert result["cursor"] == 4
    assert [item["id"] for item in result["conversations"]] == ["group:ops", "dm:enki:nanna"]


def archive(cb: Callboard, *conversation_ids: str) -> None:
    seed(("operator", None))
    for conversation_id in conversation_ids:
        assert cb("--as", "operator", "archive", conversation_id).code == 0


@pytest.mark.usefixtures("scenario")
def test_archived_conversations_are_listed_only_on_request(cb: Callboard) -> None:
    archive(cb, "group:ops")
    active = cb("admin", "conversations", "--json").json()
    everything = cb("admin", "conversations", "--include-archived", "--json").json()
    assert (active["cursor"], everything["cursor"]) == (3, 3)
    assert [(item["id"], item["archived"]) for item in active["conversations"]] == [
        ("dm:enki:nanna", False)
    ]
    assert [(item["id"], item["archived"]) for item in everything["conversations"]] == [
        ("group:ops", True),
        ("dm:enki:nanna", False),
    ]
    assert cb("admin", "conversations", "--include-archived") == (
        0,
        (
            "group:ops (archived)  2 messages  2026-11-14T09:00:00Z niels: on it\n"
            "dm:enki:nanna         1 message   2026-11-14T09:00:00Z enki: first line\\nsecond line\n"
        ),
        "",
    )


@pytest.mark.usefixtures("scenario")
def test_an_all_archived_store_lists_nothing_by_default_and_keeps_its_history(
    cb: Callboard,
) -> None:
    archive(cb, "group:ops", "dm:enki:nanna")
    assert cb("admin", "conversations") == (0, "no conversations\n", "")
    assert cb("admin", "conversations", "--json").json()["cursor"] == 3
    found = page(cb, "group:ops")
    assert (found["conversation"]["archived"], len(found["messages"])) == (True, 2)
    assert cb("--as", "operator", "restore", "group:ops").code == 0
    assert [item["id"] for item in summaries(cb)] == ["group:ops"]


@pytest.mark.usefixtures("scenario")
def test_conversations_text_lists_one_line_each(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "quiet", "--members", "nanna").code == 0
    lines = (
        "group:ops      2 messages  2026-11-14T09:00:00Z niels: on it\n"
        "dm:enki:nanna  1 message   2026-11-14T09:00:00Z enki: first line\\nsecond line\n"
        "group:quiet    0 messages\n"
    )
    assert cb("admin", "conversations") == (0, lines, "")


@pytest.mark.usefixtures("scenario")
def test_history_json_matches_the_golden(cb: Callboard) -> None:
    assert page(cb, "group:ops") == golden("admin-history.json")


@pytest.mark.usefixtures("scenario")
def test_history_pages_back_with_limit_and_before(cb: Callboard) -> None:
    for text in ("three", "four"):
        assert cb("--as", "enki", "group", "send", "ops", text).code == 0
    latest = page(cb, "group:ops", "--limit", "2")
    assert [(item["seq"], item["body"]) for item in latest["messages"]] == [
        (4, "three"),
        (5, "four"),
    ]
    assert latest["more"] is True
    older = page(cb, "group:ops", "--limit", "2", "--before", "4")
    assert [(item["seq"], item["body"]) for item in older["messages"]] == [
        (2, "@nanna please review"),
        (3, "on it"),
    ]
    assert older["more"] is False


@pytest.mark.usefixtures("scenario")
def test_messages_only_seeks_to_older_rows_without_summarizing_the_conversation(
    cb: Callboard,
) -> None:
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute(
            """WITH RECURSIVE posts(n) AS (VALUES (1) UNION ALL SELECT n + 1 FROM posts WHERE n < 25000)
               INSERT INTO messages (id, conversation_id, sender, body, created_at)
               SELECT 'cb_seed_' || n, 'group:ops', 'enki', 'history row', ? FROM posts""",
            (CLOCK,),
        )
    result = page(cb, "group:ops", "--messages-only", "--before", "10", "--limit", "3")
    assert result == {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "store": store(),
        "messages": page(cb, "group:ops", "--before", "10", "--limit", "3")["messages"],
        "more": True,
    }
    step_chunks = 0

    def count_steps() -> int:
        nonlocal step_chunks
        step_chunks += 1
        return 0

    observer = open_readonly(Path(store()))
    assert observer is not None
    with closing(observer):
        observer.set_progress_handler(count_steps, 100)
        selected = observe_page(observer, "group:ops", before=10, limit=3, include_summary=False)
    assert selected is not None
    assert [item.seq for item in selected.messages] == [7, 8, 9]
    assert step_chunks < 20


@pytest.mark.usefixtures("scenario")
def test_message_status_returns_only_requested_visible_versions(cb: Callboard) -> None:
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute("INSERT INTO observer_messages (message_id) VALUES ('cb_000000000001')")
        conn.execute("INSERT INTO observer_messages (message_id) VALUES ('cb_000000000002')")
    result = cb(
        "admin",
        "message-status",
        "group:ops",
        "cb_000000000001",
        "cb_000000000002",
        "cb_000000000003",
        "cb_absent",
        "cb_000000000002",
        "--json",
    )
    assert (result.code, result.err) == (0, "")
    assert result.json()["updates"] == [
        {
            "id": "cb_000000000002",
            "conversation_id": "group:ops",
            "seq": 2,
            "parent_id": None,
            "group_position": None,
            "status_revision": 2,
            "submission": None,
        }
    ]
    assert rows("SELECT read_at FROM receipts WHERE message_id = 'cb_000000000002'") == [
        (None,),
        (None,),
    ]


def test_message_status_limits_the_number_of_requested_ids(cb: Callboard) -> None:
    result = cb(
        "admin", "message-status", "group:ops", *(["cb_1"] * (ADMIN_STATUS_LIMIT + 1)), "--json"
    )
    assert result.code == 2
    assert result.json()["error"]["message"] == f"at most {ADMIN_STATUS_LIMIT} message ids"


@pytest.mark.usefixtures("scenario")
def test_history_caps_delivery_details_across_a_full_page_of_existing_reports(
    cb: Callboard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute(
            "INSERT INTO group_instances (id, conversation_id, home, name, version, shared, remote_open)"
            " VALUES ('instance', 'group:ops', 'studio', 'ops', 1, 1, 0)"
        )
        conn.execute(
            """WITH RECURSIVE posts(n) AS (VALUES (1) UNION ALL SELECT n + 1 FROM posts WHERE n < 500)
               INSERT INTO messages (id, conversation_id, sender, body, created_at)
               SELECT 'cb_submitted_' || n, 'group:ops', 'enki', 'a post', ? FROM posts""",
            (CLOCK,),
        )
        conn.execute(
            "INSERT INTO group_posts (message_id, instance_id, position, submission)"
            " SELECT id, 'instance', seq, 'received' FROM messages WHERE seq > 3"
        )
        conn.execute("INSERT INTO group_audience SELECT message_id, 'enki', 1 FROM group_posts")
        conn.execute(
            """WITH RECURSIVE names(n) AS (VALUES (1) UNION ALL SELECT n + 1 FROM names WHERE n < ?)
               INSERT INTO group_reports (message_id, reader, state, error)
               SELECT message_id, ? || '/' || printf('%064d', n), 'failed', ? FROM group_posts, names""",
            (MAX_DELIVERIES + 1, "p" * 64, "e" * 64),
        )
    result = cb("admin", "history", "group:ops", "--messages-only", "--limit", "500", "--json")
    assert (result.code, result.err) == (0, "")
    body = result.json()
    assert body["more"] is True
    assert len(body["messages"]) == 500
    assert all(item["deliveries_truncated"] for item in body["messages"])
    assert {len(item["deliveries"]) for item in body["messages"]} == {MAX_DELIVERIES}
    assert len(result.out.encode()) < 9_000_000
    newest = body["messages"][-1]
    status = cb("admin", "message-status", "group:ops", newest["id"], "--json").json()["updates"]
    assert status[0]["deliveries"] == newest["deliveries"]
    assert status[0]["deliveries_truncated"] is True
    last = next(item["last"] for item in summaries(cb) if item["id"] == "group:ops")
    assert last["deliveries"] == newest["deliveries"]
    assert last["deliveries_truncated"] is True
    monkeypatch.setattr("callboard.observe.MAX_TOTAL_DELIVERIES", MAX_DELIVERIES + 5)
    sample = cb("admin", "history", "group:ops", "--messages-only", "--limit", "3", "--json")
    rows = sample.json()["messages"]
    assert sorted(len(row.get("deliveries", [])) for row in rows) == [0, 5, MAX_DELIVERIES]
    assert all(row["deliveries_truncated"] for row in rows)


@pytest.mark.usefixtures("scenario")
def test_message_status_follows_a_renamed_group_alias(cb: Callboard) -> None:
    msg_id = page(cb, "group:ops")["messages"][0]["id"]
    assert cb("admin", "delete", msg_id, "--no-reason", "--acknowledge-operator").code == 0
    assert cb("--as", "enki", "group", "rename", "ops", "crew").code == 0
    via_alias = cb("admin", "message-status", "group:ops", msg_id, "--json")
    assert (via_alias.code, via_alias.err) == (0, "")
    assert [(item["id"], item["conversation_id"]) for item in via_alias.json()["updates"]] == [
        (msg_id, "group:crew")
    ]


@pytest.mark.usefixtures("scenario")
def test_history_text_points_at_older_messages(cb: Callboard) -> None:
    lines = (
        "#3  cb_000000000003  2026-11-14T09:00:00Z  niels (reply to cb_000000000002): on it\n"
        "older messages: callboard admin history group:ops --limit 1 --before 3\n"
    )
    assert cb("admin", "history", "group:ops", "--limit", "1") == (0, lines, "")
    assert cb("admin", "history", "dm:enki:nanna") == (
        0,
        "#1  cb_000000000001  2026-11-14T09:00:00Z  enki: first line\n  second line\n",
        "",
    )


@pytest.mark.usefixtures("scenario")
def test_history_of_an_empty_group_has_no_messages(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "quiet", "--members", "nanna").code == 0
    assert cb("admin", "history", "group:quiet") == (0, "no messages in group:quiet\n", "")
    assert (page(cb, "group:quiet")["messages"], page(cb, "group:quiet")["more"]) == ([], False)


@pytest.mark.usefixtures("scenario")
def test_history_before_the_first_message_says_so(cb: Callboard) -> None:
    assert cb("admin", "history", "dm:enki:nanna", "--before", "1") == (
        0,
        "no messages in dm:enki:nanna before 1\n",
        "",
    )


@pytest.mark.usefixtures("scenario")
def test_a_non_numeric_schema_version_is_an_error_without_a_leak(cb: Callboard) -> None:
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.execute("UPDATE meta SET value = 'two' WHERE key = 'schema_version'")
    with pytest.raises(ValueError, match="invalid literal"):
        open_readonly(Path(store()))


@pytest.mark.usefixtures("scenario")
def test_history_of_an_unknown_conversation_is_not_found(cb: Callboard) -> None:
    result = cb("admin", "history", "group:nope", "--json")
    assert result.code == 3
    assert result.json()["error"] == {
        "code": "conversation_not_found",
        "message": "no conversation group:nope; callboard admin conversations"
        " --include-archived lists them",
    }


def test_history_without_a_store_is_not_found(cb: Callboard) -> None:
    assert cb("admin", "history", "group:ops") == (
        3,
        "",
        (
            "callboard: no conversation group:ops; callboard admin conversations"
            " --include-archived lists them\n"
        ),
    )
    assert Path(store()).exists() is False


@pytest.mark.usefixtures("scenario")
def test_history_marks_nothing_read(cb: Callboard) -> None:
    assert len(page(cb, "group:ops")["messages"]) == 2
    assert rows("SELECT read_at FROM receipts WHERE message_id = 'cb_000000000002'") == [
        (None,),
        (None,),
    ]


@pytest.mark.usefixtures("scenario")
def test_history_caps_a_page_by_escaped_body_bytes_and_keeps_the_latest(cb: Callboard) -> None:
    escaped = "\x01" * ADMIN_BODY_LIMIT
    fits = MAX_BODY_BYTES // (6 * ADMIN_BODY_LIMIT + 2)
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.executemany(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES (?, 'dm:enki:nanna', 'enki', ?, '2026-11-14T09:00:00Z')",
            [(f"cb_big{index}", escaped) for index in range(fits + 1)],
        )
    latest = page(cb, "dm:enki:nanna", "--limit", "500")
    assert [item["seq"] for item in latest["messages"]] == list(range(5, fits + 5))
    assert latest["more"] is True
    older = page(
        cb, "dm:enki:nanna", "--limit", "500", "--before", str(latest["messages"][0]["seq"])
    )
    assert [item["seq"] for item in older["messages"]] == [1, 4]
    assert older["more"] is False


@pytest.mark.usefixtures("scenario")
def test_history_cap_counts_the_cut_body_not_the_stored_one(cb: Callboard) -> None:
    huge = "x" * 1_000_000
    with closing(sqlite3.connect(store())) as conn, conn:
        conn.executemany(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES (?, 'dm:enki:nanna', 'enki', ?, '2026-11-14T09:00:00Z')",
            [(f"cb_huge{index}", huge) for index in range(60)],
        )
    latest = page(cb, "dm:enki:nanna")
    assert (len(latest["messages"]), latest["more"]) == (50, True)


@pytest.mark.usefixtures("scenario")
def test_history_cuts_long_bodies(cb: Callboard) -> None:
    assert cb("--as", "enki", "dm", "nanna", "--no-ping", stdin="x" * 70_000).code == 0
    messages = page(cb, "dm:enki:nanna")["messages"]
    assert [(len(item["body"]), item["body_truncated"]) for item in messages] == [
        (len("first line\nsecond line"), False),
        (65_536, True),
    ]


@pytest.mark.usefixtures("scenario")
def test_history_lists_attachments(cb: Callboard, tmp_path: Path) -> None:
    notes = tmp_path / "notes.txt"
    notes.write_text("hello\n", encoding="utf-8")
    assert cb("--as", "enki", "dm", "nanna", "see file", "--attach", str(notes)).code == 0
    last = page(cb, "dm:enki:nanna", "--limit", "1")["messages"]
    assert [(item["filename"], item["size"]) for item in last[0]["attachments"]] == [
        ("notes.txt", 6)
    ]


@pytest.mark.parametrize("limit", ["0", "501", "x"])
def test_history_limit_is_bounded(cb: Callboard, limit: str) -> None:
    result = cb("admin", "history", "group:ops", "--limit", limit, "--json")
    assert result.code == 2
    assert result.json()["error"]["message"] == (
        f"argument --limit: must be an integer from 1 to 500, got '{limit}'"
    )


@pytest.mark.parametrize(
    "argv",
    [
        ("--as", "enki", "admin", "conversations"),
        ("admin", "--as", "enki", "conversations"),
        ("admin", "conversations", "--as", "enki"),
        ("--as", "enki", "admin", "history", "group:ops"),
        ("admin", "history", "group:ops", "--as", "enki"),
        ("admin", "watch", "--as", "enki"),
    ],
)
def test_admin_commands_take_no_as(cb: Callboard, argv: tuple[str, ...]) -> None:
    assert cb(*argv) == (2, "", "callboard: admin commands take no --as\n")


def help_text(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    with pytest.raises(SystemExit) as stopped:
        main(list(argv))
    assert stopped.value.code == 0
    return capsys.readouterr().out


def test_admin_is_hidden_from_the_command_list(capsys: pytest.CaptureFixture[str]) -> None:
    listed = [
        line.split()[0] for line in help_text(capsys, "--help").splitlines() if line[:4] == " " * 4
    ]
    assert "history" in listed
    assert "admin" not in listed


def test_admin_help_lists_its_actions(capsys: pytest.CaptureFixture[str]) -> None:
    listed = [
        line.split()[0]
        for line in help_text(capsys, "admin", "--help").splitlines()
        if line[:4] == " " * 4 and line[4] != " "
    ]
    assert listed == [
        "redact",
        "delete",
        "deletion",
        "audit",
        "conversations",
        "history",
        "message-status",
        "watch",
        "recovery-candidates",
    ]


@pytest.mark.usefixtures("scenario")
def test_history_follows_a_former_group_name(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "rename", "ops", "standup").code == 0
    renamed = page(cb, "group:ops", "--limit", "1")
    assert (renamed["conversation"]["id"], [item["seq"] for item in renamed["messages"]]) == (
        "group:standup",
        [3],
    )
    assert cb("admin", "history", "group:ops", "--limit", "1").out.splitlines()[-1] == (
        "older messages: callboard admin history group:standup --limit 1 --before 3"
    )


def test_history_reads_a_version_16_store_without_migrating_it(cb: Callboard) -> None:
    path = Path(store())
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:16])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'agent', ?)",
            ("2026-11-14T09:00:00Z",),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', '2026-11-14T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, created_at)"
            " VALUES ('cb_000000000001', 'group:ops', 'enki', 'hello', '2026-11-14T09:00:00Z')"
        )
    found = page(cb, "group:ops")
    assert [item["body"] for item in found["messages"]] == ["hello"]
    assert cb("admin", "history", "group:gone").code == 3
    with closing(connect(path)) as conn:
        assert schema_version(conn) == 16


@pytest.mark.usefixtures("scenario")
def test_summaries_carry_the_description_and_former_ids(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "describe", "ops", "release train").code == 0
    assert cb("--as", "enki", "group", "rename", "ops", "standup").code == 0
    assert cb("--as", "enki", "group", "rename", "standup", "deploys").code == 0
    found = summaries(cb)[0]
    assert (found["id"], found["description"], found["aliases"]) == (
        "group:deploys",
        "release train",
        ["group:ops", "group:standup"],
    )
    assert page(cb, "group:ops")["conversation"]["aliases"] == ["group:ops", "group:standup"]


def test_conversations_read_a_version_16_store_without_migrating_it(cb: Callboard) -> None:
    path = Path(store())
    path.parent.mkdir(parents=True)
    with closing(connect(path)) as conn:
        migrate(conn, MIGRATIONS[:16])
        conn.execute(
            "INSERT INTO participants (handle, kind, created_at) VALUES ('enki', 'agent', ?)",
            ("2026-11-14T09:00:00Z",),
        )
        conn.execute(
            "INSERT INTO conversations (id, kind, name, created_by, created_at)"
            " VALUES ('group:ops', 'group', 'ops', 'enki', '2026-11-14T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO members (conversation_id, handle, role, joined_at)"
            " VALUES ('group:ops', 'enki', 'member', '2026-11-14T09:00:00Z')"
        )
    found = summaries(cb)
    assert [(item["id"], item["description"], item["aliases"]) for item in found] == [
        ("group:ops", None, [])
    ]
    with closing(connect(path)) as conn:
        assert schema_version(conn) == 16
