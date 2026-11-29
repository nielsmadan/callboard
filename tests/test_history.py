import os
from contextlib import closing

import pytest

from callboard.messages import history
from callboard.paths import store_path
from callboard.store import open_store
from helpers import CLOCK, Callboard, FakeBellhop, chat_scenario, load_golden, rows

pytestmark = pytest.mark.usefixtures("ringing")


@pytest.fixture(autouse=True)
def scenario(cb: Callboard, ringing: FakeBellhop) -> None:
    chat_scenario(cb)


def test_history_json_matches_the_golden(cb: Callboard) -> None:
    result = cb("--as", "nanna", "history", "group:ops", "--json")
    assert (result.code, result.err) == (0, "")
    assert result.json() == load_golden("history.json")


def test_limit_keeps_the_latest_messages_in_order(cb: Callboard) -> None:
    for text in ("three", "four", "five"):
        assert cb("--as", "enki", "group", "send", "ops", text).code == 0
    result = cb("--as", "nanna", "history", "group:ops", "--limit", "3", "--json")
    assert [item["body"] for item in result.json()["messages"]] == ["three", "four", "five"]
    everything = cb("--as", "nanna", "history", "group:ops", "--json")
    assert len(everything.json()["messages"]) == 5


def test_recent_dm_history_seeks_the_latest_message_in_a_long_conversation() -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            """WITH RECURSIVE posts(n) AS (VALUES(1) UNION ALL SELECT n + 1 FROM posts WHERE n < 5000)
               INSERT INTO messages (id, conversation_id, sender, body, created_at)
               SELECT 'recent-' || n, 'dm:enki:nanna', 'enki', 'project update ' || n, ? FROM posts""",
            (CLOCK,),
        )
        conn.set_progress_handler(lambda: 1, 5000)
        thread, (latest,) = history(conn, "dm:enki:nanna", 1, "nanna")
        assert thread.id == "dm:enki:nanna"
        assert (latest.id, latest.body) == ("recent-5000", "project update 5000")


def test_history_by_message_id_shows_its_conversation_and_marks_nothing(cb: Callboard) -> None:
    result = cb("--as", "nanna", "history", "cb_000000000001")
    assert result == (
        0,
        "cb_000000000001  2026-11-14T09:00:00Z  enki: first line\n  second line\n",
        "",
    )
    assert rows("SELECT count(*) FROM receipts WHERE read_at IS NOT NULL") == [(0,)]


def test_history_of_an_empty_group_says_so(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "quiet", "--members", "nanna").code == 0
    assert cb("--as", "nanna", "history", "group:quiet") == (0, "no messages in group:quiet\n", "")


@pytest.mark.parametrize("limit", ["0", "-1", "x", "²", "1000001", "99999999999999999999"])
def test_a_non_positive_limit_is_a_usage_error(cb: Callboard, limit: str) -> None:
    assert cb("--as", "nanna", "history", "group:ops", "--limit", limit).code == 2


def test_a_huge_limit_is_a_usage_error_in_the_json_envelope(cb: Callboard) -> None:
    result = cb(
        "--as", "nanna", "history", "group:ops", "--limit", "99999999999999999999", "--json"
    )
    assert result.code == 2
    assert result.json()["error"] == {
        "code": "usage",
        "message": "argument --limit: must be an integer from 1 to 1000000, got '99999999999999999999'",
    }
    assert (
        len(
            cb("--as", "nanna", "history", "group:ops", "--limit", "1000000", "--json").json()[
                "messages"
            ]
        )
        == 2
    )
