import os
import shlex
from contextlib import closing

import pytest

from callboard.messages import history
from callboard.models import MessageFilter
from callboard.paths import store_path
from callboard.store import open_store
from helpers import CLOCK, Callboard, FakeBellhop, chat_scenario, load_golden, rows, seed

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
        thread, (latest,), more = history(conn, "dm:enki:nanna", 1, "nanna", MessageFilter())
        assert more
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


def post(cb: Callboard, sender: str, *argv: str, clock: str = CLOCK) -> str:
    result = cb("--as", sender, "group", "send", "pages", *argv, "--json", clock=clock)
    assert result.code == 0, result.err
    sent: str = result.json()["message"]["id"]
    return sent


def shown_ids(out: str) -> list[str]:
    return [line.split()[0] for line in out.splitlines() if line.startswith("cb_")]


def follow(cb: Callboard, out: str) -> str:
    hint = out.splitlines()[-1].split(": ", 1)[1]
    return cb(*shlex.split(hint)[1:]).out


@pytest.fixture
def pages(cb: Callboard) -> list[str]:
    seed(("utu", "utu"))
    assert cb("--as", "enki", "group", "create", "pages", "--members", "nanna,utu").code == 0
    return [post(cb, "enki", f"entry {n}") for n in range(30)]


def test_paging_back_with_the_printed_hints_shows_every_message_once(
    cb: Callboard, pages: list[str]
) -> None:
    out = cb("--as", "nanna", "history", "group:pages", "--limit", "10").out
    collected = [shown_ids(out)]
    for _ in range(len(pages)):
        if not out.splitlines()[-1].startswith("older messages: "):
            break
        out = follow(cb, out)
        collected.append(shown_ids(out))
    assert [len(page) for page in collected] == [10, 10, 10]
    assert [item for page in reversed(collected) for item in page] == pages


def test_paging_forward_with_after_shows_the_oldest_next_messages(
    cb: Callboard, pages: list[str]
) -> None:
    out = cb("--as", "nanna", "history", "group:pages", "--limit", "10", "--after", pages[4]).out
    assert shown_ids(out) == pages[5:15]
    assert out.splitlines()[-1] == (
        f"newer messages: callboard --as nanna history group:pages --limit 10 --after {pages[14]}"
    )
    assert shown_ids(follow(cb, out)) == pages[15:25]


def test_paging_forward_between_two_messages_keeps_the_upper_bound(
    cb: Callboard, pages: list[str]
) -> None:
    out = cb(
        "--as",
        "nanna",
        "history",
        "group:pages",
        "--limit",
        "3",
        "--after",
        pages[4],
        "--before",
        pages[12],
    ).out
    assert shown_ids(out) == pages[5:8]
    assert out.splitlines()[-1] == (
        "newer messages: callboard --as nanna history group:pages --limit 3"
        f" --before {pages[12]} --after {pages[7]}"
    )
    assert shown_ids(follow(cb, out)) == pages[8:11]


@pytest.mark.parametrize(
    ("argv", "more"),
    [
        (["--limit", "30"], False),
        (["--limit", "29"], True),
        (["--limit", "9", "--before", "cb_PAGE_10"], True),
        (["--limit", "10", "--before", "cb_PAGE_10"], False),
        (["--limit", "10", "--before", "cb_PAGE_10", "--after", "cb_PAGE_0"], False),
        (["--limit", "10", "--after", "cb_PAGE_20"], False),
        (["--limit", "8", "--after", "cb_PAGE_20"], True),
    ],
)
def test_more_reports_whether_matching_rows_lie_beyond_the_page(
    cb: Callboard, pages: list[str], argv: list[str], more: bool
) -> None:
    resolved = [
        pages[int(item.removeprefix("cb_PAGE_"))] if item.startswith("cb_PAGE_") else item
        for item in argv
    ]
    result = cb("--as", "nanna", "history", "group:pages", *resolved, "--json")
    assert (result.code, result.json()["more"]) == (0, more)


def test_more_ignores_rows_beyond_the_bound_that_do_not_match_the_filters(
    cb: Callboard,
) -> None:
    seed(("utu", "utu"))
    assert cb("--as", "enki", "group", "create", "pages", "--members", "nanna,utu").code == 0
    for text in ("a", "b", "c"):
        post(cb, "enki", text)
    mine = [post(cb, "utu", text) for text in ("d", "e")]
    result = cb(
        "--as", "nanna", "history", "group:pages", "--from", "utu", "--limit", "2", "--json"
    )
    assert ([m["id"] for m in result.json()["messages"]], result.json()["more"]) == (mine, False)


def test_a_hint_repeats_the_filters_and_the_limit(cb: Callboard, pages: list[str]) -> None:
    out = cb(
        "--as",
        "nanna",
        "history",
        "group:pages",
        "--from",
        "enki",
        "--since",
        "2026-11-01",
        "--limit",
        "5",
    ).out
    assert out.splitlines()[-1] == (
        "older messages: callboard --as nanna history group:pages --since 2026-11-01"
        f" --from enki --limit 5 --before {pages[25]}"
    )


def test_a_hint_repeats_the_mention_and_reply_filters(cb: Callboard) -> None:
    seed(("utu", "utu"))
    assert cb("--as", "enki", "group", "create", "pages", "--members", "nanna,utu").code == 0
    root = post(cb, "utu", "start")
    replies = [post(cb, "enki", f"@nanna reply {n}", "--reply-to", root) for n in range(3)]
    out = cb(
        "--as",
        "nanna",
        "history",
        "group:pages",
        "--mentions",
        "nanna",
        "--replies-to",
        "utu",
        "--limit",
        "2",
    ).out
    assert out.splitlines()[-1] == (
        "older messages: callboard --as nanna history group:pages --mentions nanna"
        f" --replies-to utu --limit 2 --before {replies[1]}"
    )
    assert shown_ids(follow(cb, out)) == replies[:1]


def test_filters_select_by_day_sender_mention_and_parent(cb: Callboard) -> None:
    seed(("utu", "utu"))
    assert cb("--as", "enki", "group", "create", "pages", "--members", "nanna,utu").code == 0
    old = post(cb, "enki", "old", clock="2026-11-01T10:00:00Z")
    tagged = post(cb, "utu", "@nanna ping", clock="2026-11-02T10:00:00Z")
    reply = post(cb, "nanna", "ack", "--reply-to", tagged, clock="2026-11-03T10:00:00Z")
    both = post(cb, "utu", "@nanna again", clock="2026-11-04T10:00:00Z")

    def found(*argv: str) -> list[str]:
        result = cb("--as", "nanna", "history", "group:pages", *argv, "--json")
        assert result.code == 0, result.err
        return [item["id"] for item in result.json()["messages"]]

    assert found("--since", "2026-11-03") == [reply, both]
    assert found("--before", "2026-11-02") == [old]
    assert found("--before", both) == [old, tagged, reply]
    assert found("--after", tagged) == [reply, both]
    assert found("--from", "utu") == [tagged, both]
    assert found("--mentions", "nanna") == [tagged, both]
    assert found("--from", "utu", "--mentions", "nanna", "--after", tagged) == [both]
    assert found("--replies-to", "utu") == [reply]


def test_a_bound_in_another_conversation_is_a_usage_error(cb: Callboard) -> None:
    elsewhere = cb("--as", "enki", "dm", "nanna", "elsewhere", "--json").json()["message"]["id"]
    result = cb("--as", "nanna", "history", "group:ops", "--after", elsewhere, "--json")
    assert (result.code, result.json()["error"]["code"]) == (2, "usage")


def test_a_bound_the_caller_cannot_see_is_not_a_member(cb: Callboard) -> None:
    seed(("utu", "utu"))
    private = cb("--as", "enki", "dm", "utu", "private", "--json").json()["message"]["id"]
    result = cb("--as", "nanna", "history", "group:ops", "--before", private, "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "not_a_member")


def test_an_unknown_bound_is_message_not_found(cb: Callboard) -> None:
    result = cb("--as", "nanna", "history", "group:ops", "--after", "cb_0123456789ab", "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "message_not_found")


@pytest.mark.parametrize("before", ["2026-12-01", "2026-11-30"])
def test_since_must_be_earlier_than_a_before_day(cb: Callboard, before: str) -> None:
    result = cb(
        "--as", "nanna", "history", "group:ops", "--since", "2026-12-01", "--before", before
    )
    assert (result.code, "--since 2026-12-01 must be earlier" in result.err) == (2, True)
