import os
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard.paths import store_path
from callboard.store import open_store
from callboard.threads import adopt_parent_thread
from helpers import Callboard, FakeBellhop, rows, seed

pytestmark = pytest.mark.usefixtures("ringing")


@pytest.fixture(autouse=True)
def group(cb: Callboard) -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("utu", "utu"), ("niels", None))
    created = cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu,niels")
    assert created.code == 0


def send(cb: Callboard, sender: str, *argv: str) -> str:
    result = cb("--as", sender, "group", "send", "ops", *argv, "--json")
    assert result.code == 0, result.err
    sent: str = result.json()["message"]["id"]
    return sent


def receivers(message_id: str) -> list[tuple[str, str]]:
    return rows(
        "SELECT recipient, ping FROM receipts WHERE message_id = ? ORDER BY recipient", message_id
    )


def rings(bellhop: FakeBellhop) -> list[tuple[str, str]]:
    return [
        (entry["argv"][1], entry["stdin"])
        for entry in bellhop.entries()
        if entry["argv"][0] == "send"
    ]


def test_a_reply_reaches_only_the_threads_followers(cb: Callboard, ringing: FakeBellhop) -> None:
    root = send(cb, "enki", "--thread", "Tag 0.2", "who tags the release?")
    assert rows("SELECT body FROM messages WHERE id = ?", root) == [
        ("Tag 0.2\n\nwho tags the release?",)
    ]
    before = len(rings(ringing))
    reply = send(cb, "nanna", "I can", "--reply-to", root)
    assert rows("SELECT thread_id FROM messages WHERE id = ?", reply) == [(root,)]
    assert receivers(reply) == [("enki", "idle")]
    assert rings(ringing)[before:] == [
        ("enki", f'callboard {reply} thread "Tag 0.2" in group ops from nanna: I can')
    ]


def test_a_reply_to_a_reply_joins_the_same_thread_and_its_author_follows(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    first = send(cb, "nanna", "first", "--reply-to", root)
    nested = send(cb, "utu", "nested", "--reply-to", first)
    assert rows("SELECT thread_id FROM messages WHERE id = ?", nested) == [(root,)]
    assert receivers(nested) == [("enki", "idle"), ("nanna", "idle")]
    later = send(cb, "enki", "later", "--reply-to", root)
    assert receivers(later) == [("nanna", "idle"), ("utu", "idle")]


def test_a_mention_rings_a_non_follower_and_makes_them_follow(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    tagged = send(cb, "nanna", "@utu can you look?", "--now", "--reply-to", root)
    assert receivers(tagged) == [("enki", "idle"), ("utu", "now")]
    later = send(cb, "enki", "thanks", "--reply-to", root)
    assert receivers(later) == [("nanna", "idle"), ("utu", "idle")]


def test_follow_and_unfollow_change_who_receives_replies(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    followed = cb("--as", "niels", "thread", root, "--follow", "--json").json()
    assert (followed["root"], followed["following"]) == (root, True)
    unfollowed = cb("--as", "enki", "thread", root, "--unfollow")
    assert unfollowed.out.splitlines()[-1] == (
        f"not following thread {root}; run: callboard thread {root} --follow"
    )
    reply = send(cb, "nanna", "reply", "--reply-to", root)
    assert receivers(reply) == [("niels", "none")]


def test_a_muted_follower_keeps_the_unread_reply_without_a_ring(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    assert cb("--as", "enki", "attention", "group:ops", "mute").code == 0
    reply = send(cb, "nanna", "reply", "--reply-to", root)
    assert receivers(reply) == [("enki", "none")]


def test_replies_leave_the_main_stream_and_the_root_summarises_them(cb: Callboard) -> None:
    root = send(cb, "enki", "--thread", "Tag 0.2", "who tags?")
    reply = send(cb, "nanna", "@utu please", "--reply-to", root)
    later = send(cb, "enki", "@utu and soon", "--reply-to", root)
    main = send(cb, "niels", "unrelated")
    history = cb("--as", "utu", "history", "group:ops", "--json").json()["messages"]
    assert [item["id"] for item in history] == [root, main]
    assert history[0]["replies"] == {
        "count": 2,
        "latest_at": "2026-11-14T09:00:00Z",
        "latest_sender": "enki",
    }
    read = cb("--as", "utu", "read", "group:ops", "--peek", "--json").json()
    assert read["threads"] == [
        {"root": root, "subject": "Tag 0.2", "unread": 2, "mentions": 2},
    ]
    shown = cb("--as", "utu", "read", "group:ops")
    assert shown.out.splitlines() == [
        (
            f"{root}  2026-11-14T09:00:00Z  enki"
            " [thread: 2 replies, latest enki 2026-11-14T09:00:00Z]: Tag 0.2"
        ),
        "  ",
        "  who tags?",
        f"{main}  2026-11-14T09:00:00Z  niels: unrelated",
        f'2 unread, 2 mentions in thread {root} "Tag 0.2"; run: callboard thread {root}',
    ]
    assert cb("--as", "utu", "inbox").out == (
        f'group:ops  2 unread, 2 mentions in thread {root} "Tag 0.2"\n'
    )
    thread = cb("--as", "utu", "thread", root, "--json").json()
    assert [item["id"] for item in thread["messages"]] == [root, reply, later]
    assert thread["messages"][1]["thread_id"] == root
    assert cb("--as", "utu", "inbox").out == "no unread messages\n"


def test_replies_to_a_handle_are_found_in_threads(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    reply = send(cb, "nanna", "reply", "--reply-to", root)
    found = cb("--as", "utu", "history", "group:ops", "--replies-to", "enki", "--json")
    assert [item["id"] for item in found.json()["messages"]] == [reply]


def test_a_long_reply_rings_with_a_pointer_to_the_thread(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    root = send(cb, "enki", "root")
    before = len(rings(ringing))
    reply = send(cb, "nanna", "x" * 600, "--reply-to", root)
    assert rings(ringing)[before:] == [
        (
            "enki",
            (
                f'callboard {reply} thread "root" in group ops from nanna (600 chars);'
                f" read: callboard thread {root}"
            ),
        )
    ]


def test_a_direct_message_thread_reaches_the_other_person_until_they_unfollow(
    cb: Callboard,
) -> None:
    def dm(sender: str, to: str, *argv: str) -> dict[str, Any]:
        result = cb("--as", sender, "dm", to, *argv, "--json")
        assert result.code == 0, result.err
        message: dict[str, Any] = result.json()["message"]
        return message

    root = dm("enki", "nanna", "--thread", "Parser", "the parser change")["id"]
    follow_up = dm("enki", "nanna", "also the lexer", "--reply-to", root)["id"]
    assert receivers(follow_up) == [("nanna", "idle")]
    reply = dm("nanna", "enki", "rebased", "--reply-to", root)["id"]
    assert receivers(reply) == [("enki", "idle")]
    history = cb("--as", "enki", "history", "@nanna", "--json").json()["messages"]
    assert [item["id"] for item in history] == [root]
    assert cb("--as", "enki", "thread", root, "--unfollow").code == 0
    quiet = dm("nanna", "enki", "tests pass", "--reply-to", root)["id"]
    assert receivers(quiet) == []


def test_mail_replies_stay_out_of_threads(cb: Callboard) -> None:
    sent = cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", "plan", "draft")
    assert sent.code == 0
    (first,) = rows("SELECT id FROM messages WHERE body = 'draft'")
    assert cb("--as", "nanna", "mail", "reply", first[0], "ok").code == 0
    assert rows("SELECT body, thread_id FROM messages WHERE body = 'ok'") == [("ok", None)]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ("--thread", "topic", "--reply-to", "cb_000000000001"),
            "argument --reply-to: not allowed with argument --thread",
        ),
        (("--thread", "two\nlines"), "--thread: the subject must be one non-empty line"),
        (("--thread", " "), "--thread: the subject must be one non-empty line"),
        (("--thread", "two\u2028lines"), "--thread: the subject must be one non-empty line"),
    ],
)
def test_a_thread_subject_is_one_line_and_excludes_a_reply(
    cb: Callboard, argv: tuple[str, ...], message: str
) -> None:
    result = cb("--as", "enki", "group", "send", "ops", "text", *argv, "--json")
    assert (result.code, result.json()["error"]["message"]) == (2, message)


def test_a_reply_nobody_follows_warns_the_sender(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    assert cb("--as", "enki", "thread", root, "--unfollow").code == 0
    result = cb("--as", "nanna", "group", "send", "ops", "anyone?", "--reply-to", root)
    assert (result.code, result.err) == (
        0,
        f"callboard: nobody follows thread {root}; @mention a handle to reach them\n",
    )


def test_an_away_follower_is_reported_to_the_sender(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    assert cb("--as", "enki", "away", "restarting", "--for", "30m").code == 0
    result = cb("--as", "nanna", "group", "send", "ops", "done", "--reply-to", root, "--json")
    assert [item["handle"] for item in result.json()["away"]] == ["enki"]


def test_a_subject_alone_starts_a_thread(cb: Callboard) -> None:
    root = send(cb, "enki", "--thread", "Release")
    assert rows("SELECT body FROM messages WHERE id = ?", root) == [("Release",)]


def test_a_mail_thread_has_no_follow_state(cb: Callboard) -> None:
    assert cb("--as", "enki", "mail", "send", "--to", "nanna", "--subject", "s", "draft").code == 0
    ((first,),) = rows("SELECT id FROM messages WHERE body = 'draft'")
    shown = cb("--as", "nanna", "thread", first)
    assert shown.out.splitlines()[-1].startswith(f"{first}  ")
    refused = cb("--as", "nanna", "thread", first, "--unfollow", "--json")
    assert (refused.code, refused.json()["error"]["message"]) == (
        2,
        "mail threads have no followers",
    )


def test_a_reply_to_an_old_inline_reply_joins_the_thread_of_its_tree(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    with closing(open_store(store_path(os.environ))) as conn, conn:
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender, body, parent_id, created_at)"
            " VALUES ('cb_legacy', 'group:ops', 'utu', 'old reply', ?, '2026-11-14T09:00:00Z')",
            (root,),
        )
    reply = send(cb, "nanna", "new reply", "--reply-to", "cb_legacy")
    assert rows("SELECT thread_id FROM messages WHERE id = ?", reply) == [(root,)]
    thread = cb("--as", "enki", "thread", root, "--json").json()
    assert [item["id"] for item in thread["messages"]] == [root, "cb_legacy", reply]
    later = send(cb, "enki", "later", "--reply-to", root)
    assert receivers(later) == [("nanna", "idle"), ("utu", "idle")]


def test_a_flagged_root_gives_its_thread_no_subject(cb: Callboard, ringing: FakeBellhop) -> None:
    root = send(cb, "enki", "--thread", "secret plan", "details")
    with closing(open_store(store_path(os.environ))) as conn, conn:
        conn.execute("UPDATE messages SET flagged = 1 WHERE id = ?", (root,))
    before = len(rings(ringing))
    reply = send(cb, "nanna", "@utu look", "--reply-to", root)
    assert sorted(rings(ringing)[before:]) == [
        ("enki", f"callboard {reply} thread in group ops from nanna: @utu look"),
        ("utu", f"callboard {reply} thread in group ops from nanna: @utu look"),
    ]
    inbox = cb("--as", "utu", "inbox", "--json").json()["conversations"]
    assert inbox[0]["thread"] == {"root": root, "subject": None, "subject_flagged": True}
    assert cb("--as", "utu", "inbox").out.splitlines() == [
        f"group:ops  1 unread, 1 mention in thread {root}",
        "group:ops  1 unread, 1 flagged by screening",
    ]


def test_a_thread_subject_is_quoted_and_shortened(cb: Callboard, ringing: FakeBellhop) -> None:
    subject = 'C:\\tmp "quoted" ' + "y" * 80
    root = send(cb, "enki", "--thread", subject, "body")
    before = len(rings(ringing))
    reply = send(cb, "nanna", "ok", "--reply-to", root)
    shown = 'C:\\\\tmp \\"quoted\\" ' + "y" * 43 + "…"
    assert rings(ringing)[before:] == [
        ("enki", f'callboard {reply} thread "{shown}" in group ops from nanna: ok')
    ]
    inbox = cb("--as", "enki", "inbox", "--json").json()["conversations"]
    assert inbox[0]["thread"] == {"root": root, "subject": subject[:59] + "…"}


def test_a_group_with_follow_state_can_be_deleted(cb: Callboard) -> None:
    root = send(cb, "enki", "--thread", "Release", "plan")
    assert cb("--as", "nanna", "thread", root, "--follow").code == 0
    assert cb("--as", "utu", "thread", root, "--unfollow").code == 0
    deleted = cb("--as", "niels", "group", "remove", "ops", "--force", "--json")
    assert (deleted.code, deleted.json()["group_deleted"]) == (0, True)
    assert rows("SELECT count(*) FROM thread_follows") == [(0,)]


def test_a_thread_subject_that_is_a_message_id_points_to_reply_to(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    result = cb("--as", "nanna", "group", "send", "ops", "text", "--thread", root, "--json")
    assert (result.code, result.json()["error"]["message"]) == (
        2,
        "--thread takes a subject; to reply in a thread use --reply-to MESSAGE",
    )


def test_a_direct_reply_the_other_person_unfollowed_warns_the_sender(cb: Callboard) -> None:
    root = cb("--as", "enki", "dm", "nanna", "--thread", "Parser", "x", "--json").json()
    root_id = root["message"]["id"]
    assert cb("--as", "nanna", "thread", root_id, "--unfollow").code == 0
    result = cb("--as", "enki", "dm", "nanna", "more", "--reply-to", root_id)
    assert (result.code, result.err) == (
        0,
        f"callboard: nobody follows thread {root_id}; @mention a handle to reach them\n",
    )


def test_an_away_person_who_unfollowed_a_direct_thread_is_not_reported(cb: Callboard) -> None:
    root = cb("--as", "enki", "dm", "nanna", "--thread", "Parser", "x", "--json").json()
    root_id = root["message"]["id"]
    assert cb("--as", "nanna", "thread", root_id, "--unfollow").code == 0
    assert cb("--as", "nanna", "away", "restarting", "--for", "30m").code == 0
    quiet = cb("--as", "enki", "dm", "nanna", "more", "--reply-to", root_id, "--json").json()
    assert quiet["away"] == []
    loud = cb("--as", "enki", "dm", "nanna", "@nanna more", "--reply-to", root_id, "--json")
    assert [item["handle"] for item in loud.json()["away"]] == ["nanna"]


def test_a_sent_reply_reports_its_thread(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    sent = cb("--as", "nanna", "group", "send", "ops", "x", "--reply-to", root, "--json").json()
    assert (sent["message"]["parent_id"], sent["message"]["thread_id"]) == (root, root)


def test_back_counts_a_conversation_with_threads_once(cb: Callboard) -> None:
    root = send(cb, "enki", "@utu root")
    send(cb, "nanna", "@utu reply", "--reply-to", root)
    send(cb, "niels", "@utu main")
    assert cb("--as", "utu", "away", "busy", "--for", "30m").code == 0
    back = cb("--as", "utu", "back", "--json").json()
    assert back["unread_conversations"] == 1


def test_history_filters_by_sender_and_mention_find_thread_replies(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    reply = send(cb, "utu", "@nanna over here", "--reply-to", root)
    send(cb, "niels", "unrelated")

    def found(*argv: str) -> list[str]:
        result = cb("--as", "enki", "history", "group:ops", *argv, "--json")
        return [item["id"] for item in result.json()["messages"]]

    assert found("--from", "utu") == [reply]
    assert found("--mentions", "nanna") == [reply]


def test_read_lists_unread_threads_of_that_conversation_only(cb: Callboard) -> None:
    direct = cb("--as", "enki", "dm", "nanna", "--thread", "Parser", "x", "--json").json()
    cb("--as", "enki", "dm", "nanna", "more", "--reply-to", direct["message"]["id"])
    root = send(cb, "enki", "root")
    send(cb, "utu", "@nanna reply", "--reply-to", root)
    shown = cb("--as", "nanna", "read", "group:ops", "--peek", "--json").json()
    assert [thread["root"] for thread in shown["threads"]] == [root]


def test_a_root_with_no_text_gives_its_thread_no_subject(
    cb: Callboard, ringing: FakeBellhop, tmp_path: Path
) -> None:
    notes = tmp_path / "notes.txt"
    notes.write_text("plan", encoding="utf-8")
    sent = cb("--as", "enki", "group", "send", "ops", "--attach", str(notes), "--json")
    root = sent.json()["message"]["id"]
    before = len(rings(ringing))
    reply = send(cb, "nanna", "ok", "--reply-to", root)
    assert rings(ringing)[before:] == [
        ("enki", f"callboard {reply} thread in group ops from nanna: ok")
    ]


def test_adopting_a_parent_moves_its_replies_and_follow_state_to_the_root(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    orphan = send(cb, "nanna", "arrived without its parent")
    child = send(cb, "utu", "child", "--reply-to", orphan)
    assert cb("--as", "niels", "thread", orphan, "--unfollow").code == 0
    with closing(open_store(store_path(os.environ))) as conn, conn:
        conn.execute("UPDATE messages SET parent_id = ? WHERE id = ?", (root, orphan))
        adopt_parent_thread(conn, orphan, root)
    assert rows(
        "SELECT id, thread_id FROM messages WHERE id IN (?, ?) ORDER BY seq", orphan, child
    ) == [
        (orphan, root),
        (child, root),
    ]
    assert rows("SELECT thread_id, handle, follows FROM thread_follows") == [(root, "niels", 0)]


def test_an_all_reply_reaches_every_member_who_then_follows(cb: Callboard) -> None:
    root = send(cb, "enki", "root")
    broadcast = send(cb, "nanna", "@all please read this", "--reply-to", root)
    assert receivers(broadcast) == [("enki", "idle"), ("niels", "none"), ("utu", "idle")]
    later = send(cb, "enki", "thanks", "--reply-to", root)
    assert receivers(later) == [("nanna", "idle"), ("niels", "none"), ("utu", "idle")]


def test_contacts_count_only_thread_replies_with_receipts(cb: Callboard) -> None:
    first = cb("--as", "enki", "dm", "nanna", "--thread", "Parser", "root", "--json")
    assert first.code == 0
    root = first.json()["message"]["id"]
    assert cb("--as", "enki", "thread", root, "--unfollow").code == 0
    quiet = cb("--as", "nanna", "dm", "enki", "quiet", "--reply-to", root, "--json")
    tagged = cb("--as", "nanna", "dm", "enki", "@enki please read", "--reply-to", root, "--json")
    assert quiet.code == tagged.code == 0
    assert receivers(quiet.json()["message"]["id"]) == []
    assert receivers(tagged.json()["message"]["id"]) == [("enki", "idle")]
    result = cb("--as", "enki", "contacts", "--no-probe", "--json")
    assert result.code == 0
    assert result.json()["contacts"][0]["unread_by_me"] == 1
