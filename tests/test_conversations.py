import os
import sqlite3
from contextlib import closing

from callboard.models import SCREENING_SUBJECT_WARNING
from callboard.paths import store_path
from helpers import Callboard, archive_scenario, archived_state, history_rows


def _own(cb: Callboard, handle: str, *argv: str) -> list[dict[str, object]]:
    result = cb("--as", handle, "conversations", "--json", *argv)
    assert result.code == 0, result.err
    found: list[dict[str, object]] = result.json()["conversations"]
    return found


def test_conversations_lists_own_dms_groups_and_mail_with_caller_relative_refs(
    cb: Callboard,
) -> None:
    mail = archive_scenario(cb)
    assert cb("--as", "enki", "group", "create", "other", "--members", "niels").code == 0
    assert cb("--as", "nanna", "read", "@enki").code == 0
    assert cb("--as", "nanna", "read", mail).code == 0
    assert cb("--as", "nanna", "read", "group:ops").code == 0
    mine = _own(cb, "nanna")
    assert [(item["id"], item["ref"], item["kind"]) for item in mine] == [
        ("dm:enki:nanna", "@enki", "dm"),
        ("group:ops", "group:ops", "group"),
        (mail, mail, "mail"),
    ]
    assert mine[1]["project"] == "bellhop"
    assert mine[2]["subject"] == "plan"
    assert all(item["archived"] is False for item in mine)
    assert [item["ref"] for item in _own(cb, "niels")] == ["group:ops", "group:other"]
    lines = cb("--as", "nanna", "conversations").out.splitlines()
    assert [line.split() for line in lines] == [
        ["@enki", "dm"],
        ["group:ops", "group"],
        [mail, "mail", "plan"],
    ]


def test_conversations_hides_archived_unless_asked_and_marks_them(cb: Callboard) -> None:
    archive_scenario(cb)
    assert cb("--as", "operator", "archive", "group:ops").code == 0
    assert [item["kind"] for item in _own(cb, "enki")] == ["dm", "mail"]
    both = _own(cb, "enki", "--include-archived")
    assert [(item["ref"], item["archived"]) for item in both][:2] == [
        ("@nanna", False),
        ("group:ops", True),
    ]
    assert "group:ops (archived)" in cb("--as", "enki", "conversations", "--include-archived").out
    assert "group:ops" not in cb("--as", "enki", "conversations").out


def test_conversations_lists_threads_with_nothing_unread(cb: Callboard) -> None:
    mail = archive_scenario(cb)
    assert cb("--as", "enki", "read", "group:ops").code == 0
    assert [item["id"] for item in _own(cb, "enki")] == ["dm:enki:nanna", "group:ops", mail]


def test_conversations_masks_a_flagged_mail_subject(cb: Callboard) -> None:
    mail = archive_scenario(cb)
    with closing(sqlite3.connect(store_path(os.environ))) as conn, conn:
        conn.execute("UPDATE conversations SET subject_flagged = 1 WHERE id = ?", (mail,))
    flagged = next(item for item in _own(cb, "nanna") if item["id"] == mail)
    assert (flagged["subject"], flagged["subject_flagged"]) == (None, True)
    result = cb("--as", "nanna", "conversations")
    assert result.out.splitlines()[-1].split(maxsplit=2) == [
        mail,
        "mail",
        SCREENING_SUBJECT_WARNING,
    ]


def test_conversations_needs_a_known_caller_and_changes_nothing(cb: Callboard) -> None:
    archive_scenario(cb)
    before = history_rows(), archived_state()
    assert cb("--as", "stranger", "conversations") == (
        3,
        "",
        "callboard: --as: no participant 'stranger'; run: callboard join stranger\n",
    )
    assert cb("--as", "nanna", "conversations").code == 0
    assert (history_rows(), archived_state()) == before


def test_search_archive_and_restore_follow_a_former_group_name(cb: Callboard) -> None:
    archive_scenario(cb)
    assert cb("--as", "enki", "group", "rename", "ops", "standup").code == 0
    found = cb("--as", "nanna", "search", "review", "--in", "group:ops", "--json").json()
    assert [(hit["conversation_id"], hit["message_id"]) for hit in found["matches"]] == [
        ("group:standup", "cb_000000000002")
    ]
    assert cb("--as", "operator", "archive", "group:ops") == (0, "archived group:standup\n", "")
    assert ("group:standup", 1) in archived_state()
    restored = cb("--as", "operator", "restore", "group:ops", "--json").json()
    assert (restored["conversation_id"], restored["archived"]) == ("group:standup", False)
    assert ("group:standup", 0) in archived_state()
