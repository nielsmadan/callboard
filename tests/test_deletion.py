import json
import os
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from callboard.bellhop_client import caller_for
from callboard.cli import deletion as cli_deletion
from callboard.deletion import clean_store, delete_message
from callboard.models import BellhopMessage, Runtime
from callboard.observe import batch, snapshot_with_fingerprint, status_changes
from callboard.paths import config_path, store_path
from callboard.ping import KEY_MISMATCH, Ring, Rung, record, ring_notices
from callboard.store import (
    MIGRATIONS,
    Session,
    join_participant,
    migrate,
    open_readonly,
    open_store,
    schema_version,
)
from helpers import (
    CLOCK,
    Callboard,
    FakeBellhop,
    Result,
    audit,
    enable,
    lose_outcome,
    rows,
    seed,
    send,
)

CANARY = "synthetic-canary-7f3a"
FIRST = "cb_000000000001"
REASON = "posted in the wrong conversation"
TOMBSTONE = f"[deleted]\nby enki at {CLOCK}: {REASON}"
LATER = "2026-11-14T10:00:00Z"
AFTER_WINDOW = "2026-11-22T09:00:00Z"


@pytest.fixture
def screened(
    ringing: FakeBellhop, scorer: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> FakeBellhop:
    monkeypatch.setenv("ADMISSION_SCORE", "0.01")
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    ringing.replay("status", "status-confirmed.json")
    ringing.keyed_ids()
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("utu", "sess-utu"), ("niels", None))
    enable(scorer)
    return ringing


def delete(cb: Callboard, message_id: str = FIRST, reason: str = REASON, **kwargs: Any) -> Result:
    return cb("delete", message_id, "--json", stdin=reason, **kwargs)


def operator(cb: Callboard, message_id: str = FIRST, reason: str = REASON) -> Result:
    return cb("admin", "delete", message_id, "--acknowledge-operator", "--json", stdin=reason)


def listed(cb: Callboard, message_id: str, recipient: str) -> tuple[str | None, ...]:
    found = cleanup(cb, message_id)[recipient]
    return tuple(found[key] for key in ("evidence", "detail", "notice", "notice_detail"))


def cleanup(cb: Callboard, message_id: str = FIRST) -> dict[str, dict[str, Any]]:
    result = cb("admin", "deletion", message_id, "--json")
    assert result.code == 0, result
    return {item["recipient"]: item for item in result.json()["deletion"]["recipients"]}


def notices(bellhop: FakeBellhop) -> list[dict[str, Any]]:
    return [
        entry
        for entry in bellhop.entries()
        if entry["argv"][0] == "send" and "was deleted" in entry["stdin"]
    ]


def error(result: Result) -> str:
    code: str = result.json()["error"]["code"]
    return code


def bodies() -> list[str]:
    return [body for (body,) in rows("SELECT body FROM messages ORDER BY seq")]


def ring_again(clock: str = CLOCK, seconds: float = 20.0) -> tuple[int, list[str]]:
    bell = caller_for(["bellhop"], os.environ, seconds)
    with closing(open_store(store_path(os.environ))) as conn:
        return ring_notices(conn, bell, clock)


def test_a_sender_deletes_their_message_and_every_view_shows_the_tombstone(
    cb: Callboard, screened: FakeBellhop
) -> None:
    root = send(cb, "dm", "nanna", CANARY)
    reply = send(cb, "dm", "enki", "acknowledged", "--reply-to", root, sender="nanna")
    result = delete(cb)
    assert result.code == 0, result
    assert result.json()["deletion"] == {
        "message_id": root,
        "conversation_id": "dm:enki:nanna",
        "sender": "enki",
        "deleted_by": "enki",
        "authority": "sender",
        "deleted_at": CLOCK,
        "reason": REASON,
    }
    assert result.json()["already_deleted"] is False
    views = [
        cb("--as", "nanna", "history", "@enki", "--json"),
        cb("--as", "nanna", "thread", root, "--peek", "--json"),
        cb("--as", "nanna", "read", root, "--peek", "--json"),
        cb("--as", "nanna", "search", "--in", "@enki", "--json"),
        cb("admin", "history", "dm:enki:nanna", "--json"),
        cb("admin", "conversations", "--json"),
    ]
    assert [view.code for view in views] == [0] * len(views)
    assert CANARY not in "".join(view.out + view.err for view in views)
    shown = {item["id"]: item for item in views[1].json()["messages"]}
    assert (shown[root]["body"], shown[root]["deleted"]) == (TOMBSTONE, True)
    assert (shown[reply]["parent_id"], shown[reply]["body"]) == (root, "acknowledged")
    assert "deleted" not in shown[reply]
    assert cb("--as", "nanna", "search", CANARY, "--json").json()["matches"] == []
    text = cb("--as", "nanna", "history", "@enki").out
    assert f"]: [deleted]\n  by enki at {CLOCK}: {REASON}\n" in text


def test_the_original_text_leaves_every_table(cb: Callboard, screened: FakeBellhop) -> None:
    send(cb, "dm", "nanna", CANARY)
    assert delete(cb).code == 0
    with closing(sqlite3.connect(store_path(os.environ))) as conn:
        tables = [
            name for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
        ]
        dump = json.dumps(
            [conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in tables]  # noqa: S608
        )
    assert REASON in dump
    assert CANARY not in dump


def test_only_the_session_that_sent_a_message_may_delete_it(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    theirs = send(cb, "dm", "enki", CANARY, sender="nanna")
    hidden = send(cb, "dm", "utu", CANARY, sender="nanna")
    outcomes = [delete(cb, theirs), delete(cb, hidden), delete(cb, "cb_ffffffffffff")]
    assert [(item.code, error(item)) for item in outcomes] == [(3, "message_not_found")] * 3
    assert {
        item.json()["error"]["message"].replace(mid, "ID")
        for item, mid in zip(outcomes, (theirs, hidden, "cb_ffffffffffff"), strict=True)
    } == {"no message ID sent by enki from this machine"}
    assert error(cb("--as", "nanna", "delete", theirs, "--json", stdin=REASON)) == "usage"
    monkeypatch.setenv("CALLBOARD_AS", "nanna")
    assert error(delete(cb, theirs)) == "usage"
    monkeypatch.delenv("CALLBOARD_AS")
    screened.replay("whoami", "whoami-caller-unknown.json")
    assert error(delete(cb, theirs)) == "identity_not_found"
    assert bodies() == [CANARY, CANARY]
    assert not Path(os.environ["ADMISSION_CAPTURE"]).read_text().count(REASON)


def test_the_operator_path_needs_an_acknowledgement_and_claims_no_person(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "enki", CANARY, sender="nanna")
    assert error(cb("admin", "delete", FIRST, "--json", stdin=REASON)) == "usage"
    assert error(cb("--as", "enki", "admin", "delete", FIRST, "--json", stdin=REASON)) == "usage"
    assert bodies() == [CANARY]
    result = operator(cb)
    assert result.code == 0, result
    assert (result.json()["deletion"]["authority"], result.json()["deletion"]["deleted_by"]) == (
        "local_operator",
        None,
    )
    assert bodies() == [f"[deleted]\nby the local operator at {CLOCK}: {REASON}"]


def test_an_ordinary_sender_never_sees_the_recipient_inventory(
    cb: Callboard, screened: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu").code == 0
    message_id = send(cb, "group", "send", "ops", f"@nanna {CANARY}")
    screened.replay("send", "send-target-not-found.json")
    results = [delete(cb, message_id), delete(cb, message_id), cb("delete", message_id)]
    assert [item.code for item in results] == [0, 0, 0]
    assert "nanna" not in "".join(item.out + item.err for item in results)
    (warning,) = results[0].json()["warnings"]
    assert warning.endswith(f"the local operator can run: callboard admin deletion {message_id}")
    assert set(cleanup(cb, message_id)) == {"nanna", "utu"}


@pytest.mark.parametrize(
    ("score", "code"), [("0.72", "screening_rejected"), ("0.95", "screening_rejected")]
)
def test_a_reason_screening_does_not_allow_leaves_the_message_alone(
    cb: Callboard,
    screened: FakeBellhop,
    monkeypatch: pytest.MonkeyPatch,
    score: str,
    code: str,
) -> None:
    send(cb, "dm", "nanna", CANARY)
    monkeypatch.setenv("ADMISSION_SCORE", score)
    result = delete(cb, reason="synthetic-reason-text")
    assert (result.code, error(result)) == (1, code)
    assert "synthetic-reason-text" not in result.out + result.err
    assert bodies() == [CANARY]
    assert rows("SELECT count(*) FROM message_deletions") == [(0,)]
    (event,) = audit(cb)
    assert (event["conversation_id"], event["sender"], event["recipients"]) == (
        f"deletion:{FIRST}",
        "enki",
        [],
    )
    assert "synthetic-reason-text" not in json.dumps(event)


def test_a_checker_failure_or_disabled_screening_refuses_the_deletion(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", CANARY)
    monkeypatch.setenv("ADMISSION_MALFORMED", "1")
    broken = delete(cb, reason="synthetic-reason-text")
    assert error(broken) == "screening_unavailable"
    assert "synthetic-reason-text" not in broken.out + broken.err
    config_path(os.environ).write_text("")
    disabled = delete(cb)
    assert error(disabled) == "screening_unavailable"
    message = disabled.json()["error"]["message"]
    assert "--no-reason" in message
    assert "callboard security setup" in message
    assert message.index("--no-reason") < message.index("callboard security setup")
    assert error(operator(cb)) == "screening_unavailable"
    assert bodies() == [CANARY]


def test_screening_receives_the_reason_and_never_the_message(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    assert delete(cb).code == 0
    scored = json.loads(Path(os.environ["ADMISSION_CAPTURE"]).read_text())
    assert scored["body"] == REASON
    assert CANARY not in json.dumps(scored)


@pytest.mark.parametrize("body", ["key", CANARY, "two\nlines  here"])
def test_a_reason_that_contains_the_message_is_refused_before_screening(
    cb: Callboard, screened: FakeBellhop, body: str
) -> None:
    send(cb, "dm", "nanna", body)
    capture = Path(os.environ["ADMISSION_CAPTURE"])
    capture.unlink()
    result = delete(cb, reason=f"I pasted {' '.join(body.split()).upper()} by accident")
    assert (result.code, error(result)) == (2, "usage")
    assert CANARY not in (result.out + result.err).lower()
    assert not capture.exists()
    assert bodies() == [body]


@pytest.mark.parametrize("reason", ["", "  \n ", "x" * 501])
def test_a_reason_must_be_present_and_short(
    cb: Callboard, screened: FakeBellhop, reason: str
) -> None:
    send(cb, "dm", "nanna", CANARY)
    assert error(delete(cb, reason=reason)) == "usage"
    assert bodies() == [CANARY]


def test_a_reason_on_the_command_line_is_refused_and_not_repeated_or_traced(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    for argv in (
        ("delete", FIRST, "synthetic-reason-text"),
        ("delete", FIRST, "--reason", "synthetic-reason-text"),
        ("admin", "delete", FIRST, "--reason=synthetic-reason-text"),
    ):
        result = cb(*argv, stdin="")
        assert result.code == 2
        assert "synthetic-reason-text" not in result.out + result.err
        assert "pipe the reason on stdin" in result.err
        assert "--no-reason" in result.err

        json_result = cb(*argv, "--json", stdin="")
        assert json_result.code == 2
        assert json_result.err == ""
        assert "synthetic-reason-text" not in json_result.out
        message = json_result.json()["error"]["message"]
        assert "pipe the reason on stdin" in message
        assert "--no-reason" in message
    assert "synthetic-reason-text" not in cb("log", "--json").out


def test_a_repeat_returns_the_first_result_without_screening_or_new_notices(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    first = delete(cb)
    sent = len(notices(screened))
    capture = Path(os.environ["ADMISSION_CAPTURE"])
    capture.unlink()
    again = delete(cb, reason="another reason", clock=LATER)
    assert again.json()["deletion"] == first.json()["deletion"]
    assert again.json()["already_deleted"] is True
    assert operator(cb, reason="").json()["deletion"]["reason"] == REASON
    assert not capture.exists()
    assert (sent, len(notices(screened))) == (1, 1)
    screened.replay("whoami", "whoami-caller-unknown.json")
    assert error(delete(cb)) == "identity_not_found"


def test_two_concurrent_deletions_record_one(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", CANARY)

    def second_wins(*args: Any, **kwargs: Any) -> Any:
        with closing(open_store(store_path(os.environ))) as other:
            delete_message(other, FIRST, "the other deletion", LATER, sender=None)
        return delete_message(*args, **kwargs)

    monkeypatch.setattr(cli_deletion, "delete_message", second_wins)
    result = delete(cb)
    assert (result.json()["already_deleted"], result.json()["deletion"]["reason"]) == (
        True,
        "the other deletion",
    )
    assert rows("SELECT reason FROM message_deletions") == [("the other deletion",)]


def test_the_audit_record_is_permanent_and_outlives_its_conversation(
    cb: Callboard, screened: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    message_id = send(cb, "group", "send", "ops", f"@nanna {CANARY}")
    before = delete(cb, message_id).json()["deletion"]
    assert cb("group", "remove", "ops", "--force", "--as", "niels").code == 0
    assert rows("SELECT count(*) FROM messages") == [(0,)]
    listed = cb("admin", "deletion", "--json").json()["deletions"]
    assert listed == [before]
    assert cleanup(cb, message_id)["nanna"]["evidence"] == "known"
    assert delete(cb, message_id).json()["already_deleted"] is True
    with closing(open_store(store_path(os.environ))) as conn:
        for statement in (
            "DELETE FROM message_deletions",
            "UPDATE message_deletions SET reason=''",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="permanent"):
                conn.execute(statement)


def test_attachments_receipts_and_subjects_stay(
    cb: Callboard, screened: FakeBellhop, tmp_path: Path
) -> None:
    note = tmp_path / "note.txt"
    note.write_text("attached")
    message_id = send(
        cb, "mail", "send", "--to", "nanna", "--subject", "plan", CANARY, "--attach", str(note)
    )
    assert delete(cb, message_id).code == 0
    shown = cb("--as", "nanna", "read", message_id, "--json").json()["messages"][0]
    assert [item["filename"] for item in shown["attachments"]] == ["note.txt"]
    assert Path(shown["attachments"][0]["path"]).read_text() == "attached"
    assert rows("SELECT subject FROM conversations") == [("plan",)]
    assert rows("SELECT recipient FROM receipts") == [("nanna",)]


Prepare = Callable[[Callboard, FakeBellhop], str]


def _inline(cb: Callboard, _: FakeBellhop) -> str:
    return send(cb, "dm", "nanna", CANARY)


def _read(cb: Callboard, _: FakeBellhop) -> str:
    message_id = send(cb, "dm", "nanna", CANARY, "--no-ping")
    assert cb("--as", "nanna", "read", message_id).code == 0
    return message_id


def _pointer(cb: Callboard, _: FakeBellhop) -> str:
    return send(cb, "dm", "nanna", CANARY + "x" * 600)


def _unrung(cb: Callboard, _: FakeBellhop) -> str:
    return send(cb, "dm", "nanna", CANARY, "--no-ping")


def _peeked(cb: Callboard, _: FakeBellhop) -> str:
    message_id = send(cb, "dm", "nanna", CANARY, "--no-ping")
    assert cb("--as", "nanna", "history", "@enki").code == 0
    return message_id


def _pending(cb: Callboard, bellhop: FakeBellhop) -> str:
    bellhop.replay("send", "send-pending.json")
    bellhop.replay("status", "status-pending.json")
    return send(cb, "dm", "nanna", CANARY)


def _lost(cb: Callboard, bellhop: FakeBellhop) -> str:
    lose_outcome(bellhop)
    return send(cb, "dm", "nanna", CANARY)


def _refused(cb: Callboard, bellhop: FakeBellhop) -> str:
    bellhop.replay("send", "send-target-not-found.json")
    return send(cb, "dm", "nanna", CANARY)


@pytest.mark.parametrize(
    ("prepare", "evidence", "detail", "copied"),
    [
        (_inline, "known", "inline_ring", True),
        (_read, "known", "read", False),
        (_pointer, "uncertain", "pointer_only", False),
        (_unrung, "none", "not_rung", False),
        (_peeked, "none", "not_rung", False),
        (_pending, "uncertain", "ring_unsettled", True),
        (_lost, "uncertain", "ring_unsettled", False),
        (_refused, "none", "ring_failed", False),
    ],
)
def test_only_known_recipients_are_notified(
    cb: Callboard,
    screened: FakeBellhop,
    prepare: Prepare,
    evidence: str,
    detail: str,
    copied: bool,
) -> None:
    message_id = prepare(cb, screened)
    if detail == "inline_ring":
        detail = "read"
    screened.replay("send", "send-confirmed.json")
    assert delete(cb, message_id).code == 0
    found = cleanup(cb, message_id)["nanna"]
    assert (found["evidence"], found["detail"], found["bellhop_copy"] is not None) == (
        evidence,
        detail,
        copied,
    )
    known = evidence == "known"
    assert (len(notices(screened)), found["notice"]) == ((1, "stored") if known else (0, None))
    cb("--as", "nanna", "read", message_id)
    assert cleanup(cb, message_id)["nanna"] == found


def test_a_notice_is_id_only_and_cannot_wake_or_look_like_an_unread_ring(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    assert delete(cb).code == 0
    (notice,) = notices(screened)
    assert notice["stdin"] == (
        f"Callboard message {FIRST} was deleted. Please check your local copies."
    )
    argv = notice["argv"]
    assert "--wake" not in argv
    assert argv[:4] == ["send", "sess-nanna", "--urgency", "idle"]
    assert argv[argv.index("--key") + 1] == f"delete:{FIRST}:nanna"
    assert rows("SELECT count(*) FROM messages") == [(1,)]


@pytest.mark.parametrize("prepare", [_pointer, _pending, _lost, _unrung])
def test_a_deleted_unread_message_offers_nothing_to_ring_or_recover(
    cb: Callboard, screened: FakeBellhop, prepare: Prepare
) -> None:
    message_id = prepare(cb, screened)
    screened.replay("send", "send-confirmed.json")
    assert delete(cb, message_id).code == 0
    rung = len(screened.calls())
    assert rows("SELECT ping, read_at FROM receipts") == [("none", None)]
    assert cb("doctor", "--reping", "--json").code in {0, 1}
    assert [argv for argv in screened.calls()[rung:] if argv[0] == "send"] == []


def test_a_held_or_muted_recipient_gets_a_held_notice(cb: Callboard, screened: FakeBellhop) -> None:
    first = send(cb, "dm", "nanna", CANARY)
    second = send(cb, "dm", "utu", CANARY)
    assert cb("--as", "nanna", "away").code == 0
    assert cb("--as", "utu", "attention", "@enki", "mute").code == 0
    assert (delete(cb, first).code, delete(cb, second).code) == (0, 0)
    assert [entry["argv"][3] for entry in notices(screened)] == ["hold", "hold"]


def rebind(route: str) -> None:
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "nanna", "agent", route, CLOCK, Session(replace_route="sess-nanna"))


def test_a_rebound_handle_gets_no_notice(cb: Callboard, screened: FakeBellhop) -> None:
    send(cb, "dm", "nanna", CANARY)
    rebind("sess-someone-else")
    assert delete(cb).code == 0
    found = cleanup(cb)["nanna"]
    assert (found["evidence"], found["notice"], found["notice_detail"]) == (
        "known",
        "skipped",
        "handle_rebound",
    )
    assert notices(screened) == []


def test_a_human_or_pre_upgrade_receipt_is_listed_but_not_notified(
    cb: Callboard, screened: FakeBellhop
) -> None:
    person = send(cb, "dm", "niels", CANARY)
    assert cb("--as", "niels", "read", person).code == 0
    old = send(cb, "dm", "nanna", CANARY)
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE receipts SET holder_route = NULL")
    assert (delete(cb, person).code, delete(cb, old).code) == (0, 0)
    assert listed(cb, person, "niels") == ("known", "read", "skipped", "no_local_agent")
    assert listed(cb, old, "nanna") == ("known", "read", "skipped", "holder_unknown")
    assert notices(screened) == []


@pytest.mark.parametrize(
    ("fixture", "state", "detail"),
    [
        ("send-pending.json", "stored", None),
        ("send-not-running.json", "stored", None),
        ("send-target-not-found.json", "refused", "not_delivered"),
        ("send-expired.json", "refused", "not_delivered"),
        (None, "uncertain", "outcome_unknown"),
    ],
)
def test_a_notice_is_stored_only_when_bellhop_says_so(
    cb: Callboard, screened: FakeBellhop, fixture: str | None, state: str, detail: str | None
) -> None:
    send(cb, "dm", "nanna", CANARY)
    if fixture is None:
        lose_outcome(screened)
    else:
        screened.replay("send", fixture)
    assert delete(cb).code == 0
    found = cleanup(cb)["nanna"]
    assert (found["notice"], found["notice_detail"]) == (state, detail)
    assert (found["notice_bellhop_id"] is not None) == (
        fixture is not None and "found" not in fixture
    )


def test_a_crash_after_commit_is_recovered_with_the_same_key(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", CANARY)

    def crash(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("callboard.ping.ring_one", crash)
        with pytest.raises(KeyboardInterrupt):
            delete(cb)
    assert bodies() == [TOMBSTONE]
    assert cleanup(cb)["nanna"]["notice"] == "uncertain"
    report = cb("doctor", "--reping", "--json")
    assert report.json()["deletion_notices"] == 1
    assert cleanup(cb)["nanna"]["notice"] == "stored"
    assert ring_again() == (0, [])
    (notice,) = notices(screened)
    assert f"delete:{FIRST}:nanna" in notice["argv"]


def test_a_crash_before_commit_changes_nothing(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", CANARY)

    def crash(*_: object) -> None:
        raise RuntimeError("synthetic")

    monkeypatch.setattr("callboard.deletion._silence_rings", crash)
    with pytest.raises(RuntimeError):
        delete(cb)
    assert bodies() == [CANARY]
    assert rows("SELECT count(*) FROM message_deletions") == [(0,)]
    assert rows("SELECT count(*) FROM deletion_recipients") == [(0,)]


def test_an_uncertain_notice_is_not_resent_past_the_window_or_after_a_mismatch(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    lose_outcome(screened)
    assert delete(cb).code == 0
    screened.replay("send", "send-confirmed.json")
    count = len(notices(screened))
    assert ring_again(seconds=0)[0] == 0
    assert cleanup(cb)["nanna"]["notice"] == "uncertain"
    assert ring_again(AFTER_WINDOW) == (0, [])
    found = cleanup(cb)["nanna"]
    assert (found["notice"], found["notice_detail"]) == ("uncertain", "expired")
    reply = json.loads(
        (Path(__file__).parent / "contract" / "send-replayed.json").read_text(encoding="utf-8")
    )
    reply["warnings"] = [f"key 'k' {KEY_MISMATCH} bh_1 with another target or text"]
    screened.respond("send", reply)
    assert ring_again()[0] == 0
    assert len(notices(screened)) == count + 1
    mismatched = cleanup(cb)["nanna"]
    assert (mismatched["notice_detail"], mismatched["notice_bellhop_id"]) == ("key_mismatch", None)
    assert ring_again() == (0, [])
    assert len(notices(screened)) == count + 1


def confirm_late(cb: Callboard, bellhop: FakeBellhop, message_id: str) -> None:
    payload = json.loads(
        (Path(__file__).parent / "contract" / "status-confirmed.json").read_text(encoding="utf-8")
    )
    payload["messages"][0]["id"] = cleanup(cb, message_id)["nanna"]["bellhop_copy"]
    bellhop.respond("status", payload)
    bellhop.replay("send", "send-confirmed.json")


def test_a_new_holder_that_reads_the_tombstone_gets_no_late_notice(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = _pending(cb, screened)
    assert delete(cb, message_id).code == 0
    rebind("sess-someone-else")
    screened.replay("status", "status-pending.json")
    assert cb("--as", "nanna", "read", message_id).code == 0
    confirm_late(cb, screened, message_id)
    assert cb("--as", "enki", "receipts", message_id).code == 0
    found = cleanup(cb, message_id)["nanna"]
    assert (found["evidence"], found["notice"], found["notice_detail"]) == (
        "known",
        "skipped",
        "handle_rebound",
    )
    assert notices(screened) == []


def test_a_ring_that_confirms_after_the_deletion_becomes_known_and_is_notified_once(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = _pending(cb, screened)
    assert delete(cb, message_id).code == 0
    assert cleanup(cb, message_id)["nanna"]["evidence"] == "uncertain"
    confirm_late(cb, screened, message_id)
    for _ in range(2):
        assert cb("--as", "enki", "receipts", message_id).code == 0
    found = cleanup(cb, message_id)["nanna"]
    assert (found["evidence"], found["detail"], found["notice"]) == (
        "known",
        "inline_ring_late",
        "stored",
    )
    assert len(notices(screened)) == 1


def test_a_ring_in_flight_during_the_deletion_is_recorded_as_late_evidence(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def record_after_delete(conn: sqlite3.Connection, rungs: Any, now: str) -> None:
        if rungs[0].ring.message_id == FIRST:
            assert rows("SELECT count(*) FROM message_deletions") == [(0,)]
            worker = threading.Thread(target=other_deletes)
            worker.start()
            worker.join()
        record(conn, rungs, now)

    def other_deletes() -> None:
        with closing(open_store(store_path(os.environ))) as other:
            delete_message(other, FIRST, REASON, CLOCK, sender=None)

    monkeypatch.setattr("callboard.ping.record", record_after_delete)
    assert cb("--as", "enki", "dm", "nanna", CANARY).code == 0
    found = cleanup(cb)["nanna"]
    assert (found["evidence"], found["detail"], found["notice"]) == (
        "known",
        "inline_ring_late",
        "stored",
    )
    assert rows("SELECT ping FROM receipts") == [("none",)]
    assert CANARY not in "".join(bodies())
    assert len(notices(screened)) == 1


def test_a_deletion_and_a_redaction_refuse_each_other_in_either_order(
    cb: Callboard, screened: FakeBellhop
) -> None:
    redacted = send(cb, "dm", "nanna", CANARY)
    deleted = send(cb, "dm", "nanna", CANARY)
    apply = ("--apply", "--acknowledge-maintenance")
    assert cb("admin", "redact", redacted, *apply, "--json").code in {0, 1}
    assert delete(cb, deleted).code == 0
    before = rows("SELECT * FROM messages ORDER BY seq")
    assert error(delete(cb, redacted)) == "message_redacted"
    assert error(operator(cb, redacted)) == "message_redacted"
    preview = cb("admin", "redact", deleted, "--json")
    refused = cb("admin", "redact", deleted, *apply, "--json")
    assert (error(preview), error(refused)) == ("message_deleted", "message_deleted")
    assert (refused.json()["applied"], refused.json()["verification"]) == (False, "not_started")
    assert CANARY not in preview.out + refused.out
    assert rows("SELECT * FROM messages ORDER BY seq") == before


def test_a_redaction_that_lands_during_screening_stops_the_deletion(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", CANARY)

    def after_redaction(*args: Any, **kwargs: Any) -> Any:
        assert cb(
            "admin", "redact", FIRST, "--apply", "--acknowledge-maintenance", "--json"
        ).code in {0, 1}
        return delete_message(*args, **kwargs)

    monkeypatch.setattr(cli_deletion, "delete_message", after_redaction)
    assert error(delete(cb)) == "message_redacted"
    assert bodies() == ["[redacted]"]


OLD_STORE: list[tuple[str, tuple[object, ...]]] = [
    ("participants (handle, kind, route, created_at)", ("enki", "agent", "enki", CLOCK)),
    ("participants (handle, kind, route, created_at)", ("nanna", "agent", "sess", CLOCK)),
    ("conversations (id, kind, created_by, created_at)", ("dm:enki:nanna", "dm", "enki", CLOCK)),
    (
        "members (conversation_id, handle, role, joined_at)",
        ("dm:enki:nanna", "enki", "member", CLOCK),
    ),
    (
        "members (conversation_id, handle, role, joined_at)",
        ("dm:enki:nanna", "nanna", "member", CLOCK),
    ),
    (
        "messages (id, conversation_id, sender, body, created_at)",
        (FIRST, "dm:enki:nanna", "enki", CANARY, CLOCK),
    ),
    (
        "receipts (message_id, recipient, ping, ping_state, inline, read_at)",
        (FIRST, "nanna", "idle", "confirmed", 1, CLOCK),
    ),
]


QUEUED_STORE: list[tuple[str, tuple[object, ...]]] = [
    ("participants (handle, kind, route, created_at)", ("enki", "agent", "enki", CLOCK)),
    ("participants (handle, kind, peer, created_at)", ("studio/sam", "agent", "studio", CLOCK)),
    (
        "conversations (id, kind, created_by, created_at)",
        ("dm:enki:studio/sam", "dm", "enki", CLOCK),
    ),
    (
        "members (conversation_id, handle, role, joined_at)",
        ("dm:enki:studio/sam", "enki", "member", CLOCK),
    ),
    (
        "messages (id, conversation_id, sender, body, created_at)",
        (FIRST, "dm:enki:studio/sam", "enki", CANARY, CLOCK),
    ),
    ("receipts (message_id, recipient, ping)", (FIRST, "studio/sam", "idle")),
    (
        "message_origins (message_id, machine, wire_id, fingerprint)",
        (FIRST, "laptop", "1" * 32, "f" * 64),
    ),
    (
        "federation_deliveries (message_id, recipient, peer, state)",
        (FIRST, "studio/sam", "studio", "queued"),
    ),
    (
        "federation_outbox (peer, operation, payload, message_id, recipient)",
        (
            "studio",
            "deliver_dm",
            json.dumps(
                {"origin": {"machine": "laptop", "id": "1" * 32}, "body": CANARY, "parent": None}
            ),
            FIRST,
            "studio/sam",
        ),
    ),
]


def test_a_version_21_store_upgrades_and_keeps_its_messages(
    cb: Callboard, screened: FakeBellhop
) -> None:
    path = store_path(os.environ)
    old = path.with_name("old.sqlite")
    with closing(sqlite3.connect(old, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        migrate(conn, MIGRATIONS[:21])
        for table, values in OLD_STORE:
            marks = ", ".join("?" * len(values))
            conn.execute(f"INSERT INTO {table} VALUES ({marks})", values)  # noqa: S608
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    old.rename(path)
    path.chmod(0o600)
    assert cb("admin", "deletion", "--json").json()["deletions"] == []
    with closing(sqlite3.connect(path)) as conn:
        assert schema_version(conn) == 21
    assert delete(cb).code == 0
    with closing(sqlite3.connect(path)) as conn:
        assert schema_version(conn) == len(MIGRATIONS)
    assert listed(cb, FIRST, "nanna") == ("known", "read", "skipped", "holder_unknown")
    assert notices(screened) == []


def test_a_skipped_notice_warns_the_sender_without_naming_anyone(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    theirs = send(cb, "dm", "utu", CANARY, sender="nanna")
    rebind("sess-someone-else")
    result = delete(cb)
    (warning,) = result.json()["warnings"]
    assert "were not notified" in warning
    assert "nanna" not in warning
    refused = delete(cb, theirs)
    assert refused.json()["error"]["code"] == "message_not_found"
    assert "were not notified" not in refused.out + refused.err


def test_an_operator_is_told_who_was_not_notified_and_why(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    rebind("sess-someone-else")
    assert operator(cb).json()["warnings"] == [
        f"{FIRST} for enki: notice skipped (holder_unknown)",
        f"{FIRST} for nanna: notice skipped (handle_rebound)",
    ]


def test_a_dm_queued_before_the_upgrade_counts_as_possibly_sent_not_delivered(
    cb: Callboard, screened: FakeBellhop
) -> None:
    path = store_path(os.environ)
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        migrate(conn, MIGRATIONS[:21])
        for table, values in QUEUED_STORE:
            marks = ", ".join("?" * len(values))
            conn.execute(f"INSERT INTO {table} VALUES ({marks})", values)  # noqa: S608
    path.chmod(0o600)

    def preview() -> tuple[int, int]:
        before = path.read_bytes()
        found = cb("admin", "redact", FIRST, "--json").json()
        assert path.read_bytes() == before
        return found["unconfirmed_peer_deliveries"], found["recorded_peer_deliveries"]

    assert preview() == (0, 0)
    with closing(sqlite3.connect(path)) as conn:
        assert schema_version(conn) == 21
    open_store(path).close()
    assert preview() == (1, 0)
    assert error(cb("admin", "redact", FIRST, "--apply", "--json")) == "usage"
    assert bodies() == [CANARY]
    assert operator(cb).code == 0
    found = cleanup(cb)["studio/sam"]
    assert (found["evidence"], found["detail"], found["notice"]) == ("uncertain", "peer_copy", None)


def test_observers_get_the_tombstone_and_a_fresh_structure(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    conn = open_readonly(store_path(os.environ))
    assert conn is not None
    with closing(conn):
        found, revision = snapshot_with_fingerprint(conn)
        assert delete(cb).code == 0
        empty, current = batch(conn, found.cursor)
        (update,) = status_changes(conn, found.status_cursor or 0, empty).updates
    assert (update.id, update.tombstone) == (FIRST, TOMBSTONE)
    assert current.structure != revision.structure
    status = cb("admin", "message-status", "dm:enki:nanna", FIRST, "--json").json()["updates"][0]
    assert (status["deleted"], status["body"]) == (True, TOMBSTONE)


def test_missing_records_and_bad_ids_are_named(cb: Callboard, bellhop: FakeBellhop) -> None:
    assert error(cb("admin", "deletion", FIRST, "--json")) == "message_not_found"
    assert cb("admin", "deletion").out == "no deletions\n"
    assert error(operator(cb)) == "message_not_found"
    assert not store_path(os.environ).exists()
    assert error(cb("admin", "deletion", "cb_1", "--json")) == "usage"
    assert error(operator(cb, "group:ops")) == "usage"


def test_the_cleanup_list_reads_as_text(cb: Callboard, screened: FakeBellhop) -> None:
    send(cb, "dm", "nanna", CANARY)
    result = cb("admin", "delete", FIRST, "--acknowledge-operator", stdin=REASON)
    where = f"{FIRST} from enki in dm:enki:nanna"
    assert result.out.splitlines()[:3] == [
        f"deleted: {where} deleted by (local operator) at {CLOCK}: {REASON}",
        "session handle observed, not verified: enki",
        "queued copies canceled: 0",
    ]
    author, reader = result.out.splitlines()[4:]
    assert author == "  enki  author (author); notice skipped (holder_unknown)"
    assert reader.startswith("  nanna  known (read); bellhop copy bh_")
    assert reader.endswith("; notice stored")


def test_a_store_without_open_notices_is_not_locked_to_look_for_them(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    assert delete(cb).code == 0
    with closing(sqlite3.connect(store_path(os.environ), isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with closing(open_store(store_path(os.environ))) as conn:
            conn.execute("PRAGMA busy_timeout = 0")
            bell = caller_for(["bellhop"], os.environ, 20.0)
            assert ring_notices(conn, bell, CLOCK, FIRST) == (0, [])
        writer.execute("ROLLBACK")


NEXT_DAY = "2026-11-15T09:00:00Z"


def status_reply(bellhop: FakeBellhop, *entries: tuple[str, str], fixture: str) -> None:
    source = Path(__file__).parent / "contract" / fixture
    payload = json.loads(source.read_text(encoding="utf-8"))
    (template,) = payload["messages"]
    payload["messages"] = [{**template, "id": found, "state": state} for found, state in entries]
    bellhop.respond("status", payload)


def bellhop_ids() -> dict[str, str]:
    return dict(rows("SELECT recipient, bellhop_id FROM receipts"))


def test_an_old_ring_is_checked_again_before_the_deletion(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = _pending(cb, screened)
    status_reply(screened, (bellhop_ids()["nanna"], "confirmed"), fixture="status-confirmed.json")
    screened.replay("send", "send-confirmed.json")
    assert delete(cb, message_id, clock=NEXT_DAY).code == 0
    assert listed(cb, message_id, "nanna") == ("known", "read", "stored", None)
    assert len(notices(screened)) == 1


@pytest.mark.parametrize("command", ["receipts", "doctor"])
def test_an_old_ring_confirmed_long_after_the_deletion_is_notified_once(
    cb: Callboard, screened: FakeBellhop, command: str
) -> None:
    message_id = _pending(cb, screened)
    assert delete(cb, message_id).code == 0
    confirm_late(cb, screened, message_id)
    argv = {
        "receipts": ("--as", "enki", "receipts", message_id),
        "doctor": ("doctor", "--reping"),
    }[command]
    for _ in range(3):
        cb(*argv, clock=NEXT_DAY)
    assert listed(cb, message_id, "nanna") == ("known", "inline_ring_late", "stored", None)
    assert len(notices(screened)) == 1
    assert rows("SELECT ping FROM receipts") == [("none",)]


def test_a_partial_status_answer_settles_only_what_it_names(
    cb: Callboard, screened: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu").code == 0
    screened.replay("send", "send-pending.json")
    screened.replay("status", "status-pending.json")
    message_id = send(cb, "group", "send", "ops", f"@nanna @utu {CANARY}")
    status_reply(screened, (bellhop_ids()["nanna"], "confirmed"), fixture="status-confirmed.json")
    assert delete(cb, message_id, clock=NEXT_DAY).code == 0
    assert listed(cb, message_id, "nanna")[0] == "known"
    assert listed(cb, message_id, "utu") == ("uncertain", "ring_unsettled", None, None)


@pytest.mark.parametrize("answer", ["error", "missing", "failed"])
def test_an_unhelpful_status_answer_stays_uncertain(
    cb: Callboard, screened: FakeBellhop, answer: str
) -> None:
    message_id = _pending(cb, screened)
    if answer == "error":
        failure = {"code": "internal_error", "message": "synthetic"}
        screened.respond(
            "status", {"schema_version": 1, "status": "error", "exit_code": 1, "error": failure}
        )
    elif answer == "missing":
        status_reply(screened, fixture="status-confirmed.json")
    else:
        status_reply(screened, (bellhop_ids()["nanna"], "failed"), fixture="status-confirmed.json")
    assert delete(cb, message_id, clock=NEXT_DAY).code == 0
    assert cb("doctor", "--reping", clock=NEXT_DAY).code in {0, 1}
    assert listed(cb, message_id, "nanna") == ("uncertain", "ring_unsettled", None, None)
    assert notices(screened) == []


def test_a_ring_recorded_as_expired_is_uncertain_and_not_ruled_out(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = _pending(cb, screened)
    status_reply(screened, (bellhop_ids()["nanna"], "failed"), fixture="status-confirmed.json")
    assert cb("--as", "enki", "receipts", message_id).code == 0
    assert rows("SELECT ping_state FROM receipts") == [("failed",)]
    assert delete(cb, message_id).code == 0
    assert listed(cb, message_id, "nanna") == ("uncertain", "ring_undelivered", None, None)


def test_late_checks_are_batched_limited_and_rotate(cb: Callboard, screened: FakeBellhop) -> None:
    many_unsettled(cb, screened)
    status_reply(screened, fixture="status-confirmed.json")
    first, second = status_calls(cb, screened, CLOCK), status_calls(cb, screened, LATER)
    assert [len(batch) for batch in first] == [50, 50, 50, 50]
    assert [found for batch in second for found in batch][:30] == [
        f"bh_{n:012x}" for n in range(200, 230)
    ]


def test_late_checks_stop_at_the_first_failed_lookup(cb: Callboard, screened: FakeBellhop) -> None:
    many_unsettled(cb, screened)
    failure = {"code": "internal_error", "message": "synthetic"}
    screened.respond(
        "status", {"schema_version": 1, "status": "error", "exit_code": 1, "error": failure}
    )
    assert [len(batch) for batch in status_calls(cb, screened, CLOCK)] == [50]


def many_unsettled(cb: Callboard, bellhop: FakeBellhop) -> None:
    message_id = _pending(cb, bellhop)
    assert delete(cb, message_id).code == 0
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("DELETE FROM deletion_recipients")
        conn.executemany(
            "INSERT INTO deletion_recipients"
            " (message_id, recipient, evidence, detail, bellhop_copy)"
            " VALUES (?, ?, 'uncertain', 'ring_unsettled', ?)",
            [(message_id, f"agent{n}", f"bh_{n:012x}") for n in range(230)],
        )


def status_calls(cb: Callboard, bellhop: FakeBellhop, clock: str) -> list[list[str]]:
    before = len(bellhop.calls())
    cb("doctor", "--reping", clock=clock)
    return [argv[1:-1] for argv in bellhop.calls()[before:] if argv[0] == "status"]


@pytest.mark.parametrize(
    ("reason", "refused"),
    [
        ("it said rotate the st by mistake", True),
        ("it said ROTATE\n the   ST by mistake", True),
        ("it said:rotate the s0 by mistake", True),
        ("it said:rotate the by mistake", False),
    ],
)
def test_a_reason_with_twelve_characters_of_the_message_never_leaves_the_process(
    cb: Callboard, screened: FakeBellhop, reason: str, refused: bool
) -> None:
    send(cb, "dm", "nanna", "please rotate the staging key tonight")
    capture = Path(os.environ["ADMISSION_CAPTURE"])
    capture.unlink()
    result = delete(cb, reason=reason)
    if not refused:
        assert result.code == 0
        assert json.loads(capture.read_text())["body"] == reason
        return
    assert (result.code, error(result)) == (2, "usage")
    everything = result.out + result.err + cb("log", "--json").out + cb("admin", "audit").out
    assert "rotate" not in everything.lower()
    assert "it said" not in everything
    assert not capture.exists()
    assert bodies() == ["please rotate the staging key tonight"]


def test_the_quote_check_runs_again_on_the_stored_text_inside_the_transaction(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "dm", "nanna", CANARY)

    def changed_first(conn: sqlite3.Connection, *args: Any, **kwargs: Any) -> Any:
        conn.execute("UPDATE messages SET body = ?", (f"text about {REASON}",))
        return delete_message(conn, *args, **kwargs)

    monkeypatch.setattr(cli_deletion, "delete_message", changed_first)
    result = delete(cb)
    assert (result.code, error(result)) == (2, "usage")
    assert REASON not in result.out + result.err
    assert bodies() == [f"text about {REASON}"]
    assert rows("SELECT count(*) FROM message_deletions") == [(0,)]


def test_another_session_cannot_read_an_existing_deletion_by_retrying(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    assert delete(cb).code == 0
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE participants SET route = NULL WHERE handle = 'enki'")
        conn.execute("UPDATE participants SET route = 'enki' WHERE handle = 'utu'")
    result = delete(cb)
    assert (result.code, error(result)) == (3, "message_not_found")
    assert REASON not in result.out + result.err
    assert "nanna" not in result.out + result.err


def from_session(cb: Callboard, *argv: str) -> str:
    result = cb(*argv, "--json")
    assert result.code == 0, result
    identifier: str = result.json()["message"]["id"]
    return identifier


def test_an_operator_deletion_notifies_the_author_once_without_waking(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = from_session(cb, "dm", "nanna", CANARY, "--no-ping")
    screened.replay("whoami", "whoami-caller-unknown.json")
    result = operator(cb, message_id)
    assert result.code == 0
    assert result.json()["deletion"]["observed_handle"] is None
    assert listed(cb, message_id, "enki") == ("author", "author", "stored", None)
    assert operator(cb, message_id).json()["already_deleted"] is True
    assert cb("doctor", "--reping").code in {0, 1}
    (notice,) = notices(screened)
    assert notice["argv"][:4] == ["send", "enki", "--urgency", "idle"]
    assert "--wake" not in notice["argv"]
    assert CANARY not in notice["stdin"]


def test_an_author_whose_session_is_not_known_is_listed_and_not_guessed(
    cb: Callboard, screened: FakeBellhop
) -> None:
    named = send(cb, "dm", "nanna", CANARY, "--no-ping")
    moved = from_session(cb, "dm", "nanna", CANARY, "--no-ping")
    screened.replay("whoami", "whoami-caller-unknown.json")
    assert operator(cb, named).code == 0
    assert listed(cb, named, "enki") == ("author", "author", "skipped", "holder_unknown")
    with closing(open_store(store_path(os.environ))) as conn:
        join_participant(conn, "enki", "agent", "sess-new", CLOCK, Session(replace_route="enki"))
    assert operator(cb, moved).code == 0
    assert listed(cb, moved, "enki") == ("author", "author", "skipped", "handle_rebound")
    assert notices(screened) == []


def test_the_observed_handle_comes_from_the_session_and_only_the_operator_sees_it(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    message_id = from_session(cb, "dm", "nanna", CANARY, "--no-ping")
    monkeypatch.setenv("CALLBOARD_AS", "utu")
    result = operator(cb, message_id)
    monkeypatch.delenv("CALLBOARD_AS")
    found = result.json()["deletion"]
    assert (found["authority"], found["deleted_by"], found["observed_handle"]) == (
        "local_operator",
        None,
        "enki",
    )
    assert listed(cb, message_id, "enki") == ("author", "author", "stored", None)
    assert len(notices(screened)) == 1
    assert "observed" not in delete(cb, message_id).out


def test_a_session_that_took_over_the_handle_is_not_taken_for_the_author(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = from_session(cb, "dm", "nanna", CANARY, "--no-ping")
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE messages SET sender_route = 'sess-before'")
    result = operator(cb, message_id)
    assert result.json()["deletion"]["observed_handle"] == "enki"
    assert listed(cb, message_id, "enki") == ("author", "author", "skipped", "handle_rebound")
    assert len(result.json()["warnings"]) == 1
    assert notices(screened) == []


@pytest.mark.parametrize("in_flight", [False, True])
def test_a_late_confirmation_is_recorded_and_not_notified_after_the_group_is_gone(
    cb: Callboard, screened: FakeBellhop, monkeypatch: pytest.MonkeyPatch, in_flight: bool
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    screened.replay("send", "send-pending.json")
    screened.replay("status", "status-pending.json")

    def record_after_delete(conn: sqlite3.Connection, rungs: Any, now: str) -> None:
        if in_flight and rungs[0].ring.message_id == FIRST:
            delete_message(conn, FIRST, REASON, CLOCK, sender="enki")
        record(conn, rungs, now)

    monkeypatch.setattr("callboard.ping.record", record_after_delete)
    message_id = send(cb, "group", "send", "ops", f"@nanna {CANARY}")
    if not in_flight:
        assert delete(cb, message_id).code == 0
    assert listed(cb, message_id, "nanna")[0] == "uncertain"
    confirm_late(cb, screened, message_id)
    assert cb("group", "remove", "ops", "--force", "--as", "niels").code == 0
    assert rows("SELECT count(*) FROM receipts") == [(0,)]
    cb("doctor", "--reping", clock=NEXT_DAY)
    assert listed(cb, message_id, "nanna") == (
        "known",
        "inline_ring_late",
        "skipped",
        "group_deleted",
    )
    assert notices(screened) == []


def test_a_late_pointer_ring_does_not_turn_ringing_back_on(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = send(cb, "dm", "nanna", CANARY, "--no-ping")
    assert delete(cb, message_id).code == 0
    ring = Ring(message_id, "nanna", "sess-nanna", "idle", "enki", "pointer", remote=True)
    sent = BellhopMessage("bh_00000000000a", "pending", None, None)
    with closing(open_store(store_path(os.environ))) as conn:
        record(conn, [Rung(ring, sent, False, ())], CLOCK)
    assert rows("SELECT ping, bellhop_id FROM receipts") == [("none", "bh_00000000000a")]


@pytest.mark.parametrize("argv", [("doctor", "--reping"), ("--as", "utu", "dm", "nanna", "next")])
@pytest.mark.parametrize("inline", [True, False])
def test_a_read_message_left_to_ring_is_never_rung_again_once_deleted(
    cb: Callboard, screened: FakeBellhop, argv: tuple[str, ...], inline: bool
) -> None:
    screened.replay("send", "send-usage.json")
    message_id = send(cb, "dm", "nanna", CANARY if inline else CANARY + "x" * 600)
    assert rows("SELECT ping_state, bellhop_id FROM receipts") == [("pending", None)]
    assert cb("--as", "nanna", "read", message_id).code == 0
    screened.replay("send", "send-not-running.json")
    before = len(screened.calls())
    assert delete(cb, message_id).code == 0
    assert cb(*argv).code in {0, 1}
    sent = [entry for entry in screened.calls()[before:] if entry[0] == "send"]
    about = [entry for entry in sent if any(message_id in part for part in entry)]
    assert [entry[entry.index("--key") + 1] for entry in about] == [f"delete:{message_id}:nanna"]
    assert "--wake" not in about[0]
    assert REASON not in "".join(entry["stdin"] or "" for entry in screened.entries())


@pytest.mark.parametrize("argv", [("inbox",), ("back",), ("receipts", "cb_000000000002")])
@pytest.mark.parametrize("clock", [CLOCK, "2026-11-14T09:10:00Z"])
def test_a_confirmation_found_by_an_ordinary_command_sends_the_notice(
    cb: Callboard, screened: FakeBellhop, argv: tuple[str, ...], clock: str
) -> None:
    message_id = _pending(cb, screened)
    other = send(cb, "dm", "nanna", "unrelated")
    assert delete(cb, message_id).code == 0
    status_reply(
        screened,
        *((found, "confirmed") for (found,) in rows("SELECT bellhop_id FROM receipts")),
        fixture="status-confirmed.json",
    )
    screened.replay("send", "send-confirmed.json")
    with closing(open_store(store_path(os.environ))) as conn:
        if argv[0] == "receipts":
            conn.execute(
                "UPDATE receipts SET ping_state = 'confirmed' WHERE message_id != ?", (other,)
            )
    assert cb("--as", "nanna", *argv, clock=clock).code == 0
    assert listed(cb, message_id, "nanna") == ("known", "inline_ring_late", "stored", None)
    assert cb("--as", "nanna", *argv, clock=clock).code == 0
    assert len(notices(screened)) == 1


def test_a_recipient_first_confirmed_after_the_retry_window_is_still_notified(
    cb: Callboard, screened: FakeBellhop
) -> None:
    message_id = _pending(cb, screened)
    assert delete(cb, message_id).code == 0
    confirm_late(cb, screened, message_id)
    assert cb("doctor", "--reping", clock=AFTER_WINDOW).code in {0, 1}
    assert listed(cb, message_id, "nanna") == ("known", "inline_ring_late", "stored", None)
    assert len(notices(screened)) == 1


def test_a_failed_notice_is_not_retried_by_ordinary_commands(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    lose_outcome(screened)
    assert delete(cb).code == 0
    for _ in range(3):
        assert cb("--as", "nanna", "inbox").code == 0
    assert len(notices(screened)) == 1


@pytest.mark.parametrize("remove", [delete, operator])
def test_a_notice_waiting_for_a_stopped_agent_is_no_problem(
    cb: Callboard, screened: FakeBellhop, remove: Callable[..., Result]
) -> None:
    message_id = from_session(cb, "dm", "nanna", CANARY)
    screened.replay("send", "send-not-running.json")
    result = remove(cb, message_id)
    assert result.json()["warnings"] == []
    assert listed(cb, message_id, "nanna")[2:] == ("stored", None)
    assert "--wake" not in result.out + result.err


def test_reping_reports_a_failed_notice_without_names_or_wake_advice(
    cb: Callboard, screened: FakeBellhop
) -> None:
    send(cb, "dm", "nanna", CANARY)
    lose_outcome(screened)
    assert delete(cb).code == 0
    assert ring_again() == (
        0,
        [
            (
                f"a deletion notice for {FIRST} is uncertain (outcome_unknown);"
                f" callboard admin deletion {FIRST} lists it"
            )
        ],
    )
    screened.replay("send", "send-not-running.json")
    assert ring_again() == (1, [])


@pytest.mark.parametrize("kind", ["group", "mail", "mail-reply"])
def test_the_author_of_a_group_post_or_mail_is_notified(
    cb: Callboard, screened: FakeBellhop, kind: str
) -> None:
    if kind == "group":
        assert cb("group", "create", "ops", "--members", "nanna").code == 0
        message_id = from_session(cb, "group", "send", "ops", CANARY)
    elif kind == "mail":
        message_id = from_session(cb, "mail", "send", "--to", "nanna", "--subject", "s", CANARY)
    else:
        first = send(cb, "mail", "send", "--to", "enki", "--subject", "s", "hello", sender="nanna")
        message_id = from_session(cb, "mail", "reply", first, CANARY)
    assert operator(cb, message_id).code == 0
    assert listed(cb, message_id, "enki") == ("author", "author", "stored", None)


@pytest.mark.parametrize("left", ["nanna", "enki"])
def test_a_former_group_member_gets_no_notice(
    cb: Callboard, screened: FakeBellhop, left: str
) -> None:
    assert cb("group", "create", "ops", "--members", "nanna,utu").code == 0
    message_id = from_session(cb, "group", "send", "ops", f"@nanna @utu {CANARY}")
    assert cb("--as", "utu", "group", "remove", "ops", left).code == 0
    result = operator(cb, message_id)
    found = {name: item["notice_detail"] for name, item in cleanup(cb, message_id).items()}
    assert found == {name: "not_a_member" if name == left else None for name in found}
    assert set(found) == {"enki", "nanna", "utu"}
    assert listed(cb, message_id, left)[2] == "skipped"
    assert result.json()["warnings"] == [f"{message_id} for {left}: notice skipped (not_a_member)"]
    assert len(notices(screened)) == 2


def test_a_member_removed_before_a_retry_gets_no_notice(
    cb: Callboard, screened: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    screened.replay("send", "send-pending.json")
    screened.replay("status", "status-pending.json")
    message_id = send(cb, "group", "send", "ops", f"@nanna {CANARY}")
    assert delete(cb, message_id).code == 0
    assert cb("--as", "enki", "group", "remove", "ops", "nanna").code == 0
    confirm_late(cb, screened, message_id)
    assert cb("doctor", "--reping").code in {0, 1}
    assert listed(cb, message_id, "nanna") == (
        "known",
        "inline_ring_late",
        "skipped",
        "not_a_member",
    )
    assert notices(screened) == []


@pytest.mark.parametrize("with_screening", [False, True])
@pytest.mark.parametrize("as_operator", [False, True])
def test_no_reason_deletes_without_stdin_or_screening(
    cb: Callboard,
    ringing: FakeBellhop,
    scorer: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_screening: bool,
    as_operator: bool,
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    ringing.replay("status", "status-confirmed.json")
    ringing.keyed_ids()
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    if with_screening:
        monkeypatch.setenv("ADMISSION_SCORE", "0.01")
        enable(scorer)
        capture = Path(os.environ["ADMISSION_CAPTURE"])
    else:
        capture = None
    message_id = send(cb, "dm", "nanna", CANARY)
    if with_screening:
        monkeypatch.setenv("ADMISSION_SCORE", "0.95")
    if capture is not None and capture.exists():
        capture.unlink()

    def fail_stdin() -> str:
        raise AssertionError("stdin must not be read with --no-reason")

    monkeypatch.setattr(Runtime, "stdin", staticmethod(fail_stdin), raising=False)
    argv = (
        ("admin", "delete", message_id, "--acknowledge-operator", "--no-reason", "--json")
        if as_operator
        else ("delete", message_id, "--no-reason", "--json")
    )
    result = cb(*argv, stdin="piped-reason-that-must-be-ignored")
    assert result.code == 0, result
    data = result.json()
    assert data["already_deleted"] is False
    assert data["deletion"]["reason"] == "no reason given"
    if capture is not None:
        assert not capture.exists()
    who = "the local operator" if as_operator else "enki"
    assert bodies() == [f"[deleted]\nby {who} at {CLOCK}: no reason given"]
    repeat = cb(*argv)
    assert repeat.code == 0
    assert repeat.json()["already_deleted"] is True
    assert repeat.json()["deletion"]["reason"] == "no reason given"


def test_no_reason_deletes_message_containing_the_fixed_text(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    message_id = send(cb, "dm", "nanna", "no reason given")
    result = cb("delete", message_id, "--no-reason", "--json")
    assert result.code == 0, result
    assert result.json()["deletion"]["reason"] == "no reason given"
    assert bodies() == [f"[deleted]\nby enki at {CLOCK}: no reason given"]


def _assert_no_bytes_in_store(needle: bytes) -> None:
    db = store_path(os.environ)
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{db}{suffix}")
        if candidate.exists():
            assert needle not in candidate.read_bytes(), candidate.name


@pytest.mark.parametrize("as_operator", [False, True])
def test_deleting_long_message_erases_overflow_pages_and_wal(
    cb: Callboard, ringing: FakeBellhop, as_operator: bool
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    chunks = [f"synthetic-overflow-chunk-{index:04d}-7f3a" for index in range(300)]
    long_body = " ".join(chunks)
    assert len(long_body.encode("utf-8")) > 8000
    message_id = send(cb, "dm", "nanna", long_body)
    argv = (
        ("admin", "delete", message_id, "--acknowledge-operator", "--no-reason", "--json")
        if as_operator
        else ("delete", message_id, "--no-reason", "--json")
    )
    result = cb(*argv)
    assert result.code == 0, result
    assert result.json()["store_cleaned"] is True
    _assert_no_bytes_in_store(b"synthetic-overflow-chunk-")


def test_deleting_message_that_got_thread_id_later_erases_all_copies(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    marker = "synthetic-thread-rebuilt-7f3a"
    root = send(cb, "dm", "nanna", "root message")
    message_id = send(cb, "dm", "nanna", marker)
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute("UPDATE messages SET thread_id = ? WHERE id = ?", (root, message_id))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    result = cb("delete", message_id, "--no-reason", "--json")
    assert result.code == 0, result
    assert result.json()["store_cleaned"] is True
    _assert_no_bytes_in_store(marker.encode("utf-8"))


def test_deleting_message_after_neighbours_grew_erases_all_copies(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    marker = "synthetic-neighbour-target-7f3a"
    target = send(cb, "dm", "nanna", marker)
    other1 = send(cb, "dm", "nanna", "short-one")
    other2 = send(cb, "dm", "nanna", "short-two")
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "UPDATE messages SET body = ? WHERE id IN (?, ?)",
            ("expanded-" + ("x" * 2000), other1, other2),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    result = cb("delete", target, "--no-reason", "--json")
    assert result.code == 0, result
    assert result.json()["store_cleaned"] is True
    _assert_no_bytes_in_store(marker.encode("utf-8"))


def test_deleting_message_after_queue_row_delivered_erases_all_copies(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    marker = "synthetic-queued-copy-7f3a"
    message_id = send(cb, "dm", "nanna", marker)
    with closing(open_store(store_path(os.environ))) as conn:
        conn.execute(
            "INSERT INTO federation_outbox (peer, operation, payload) VALUES (?, ?, ?)",
            ("studio", "dm", json.dumps({"id": message_id, "body": marker})),
        )
        conn.commit()
        conn.execute("DELETE FROM federation_outbox WHERE peer = 'studio'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    result = cb("delete", message_id, "--no-reason", "--json")
    assert result.code == 0, result
    assert result.json()["store_cleaned"] is True
    _assert_no_bytes_in_store(marker.encode("utf-8"))


@pytest.mark.parametrize("as_operator", [False, True])
def test_open_reader_warns_and_repeat_after_close_cleans_store(
    cb: Callboard, ringing: FakeBellhop, as_operator: bool
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    marker = "synthetic-reader-held-7f3a"
    message_id = send(cb, "dm", "nanna", marker)
    argv = (
        ("admin", "delete", message_id, "--acknowledge-operator", "--no-reason", "--json")
        if as_operator
        else ("delete", message_id, "--no-reason", "--json")
    )
    reader = open_readonly(store_path(os.environ))
    assert reader is not None
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM messages").fetchone()
        result = cb(*argv)
        assert result.code == 0, result
        data = result.json()
        assert data["already_deleted"] is False
        assert data["store_cleaned"] is False
        expected_warning = (
            "the old text may still be in the store's files; run the same command again"
        )
        assert expected_warning in data["warnings"]
        assert expected_warning in result.err
    finally:
        reader.close()
    repeat = cb(*argv)
    assert repeat.code == 0, repeat
    repeat_data = repeat.json()
    assert repeat_data["already_deleted"] is True
    assert repeat_data["store_cleaned"] is True
    assert repeat_data["warnings"] == []
    assert repeat_data["deletion"]["reason"] == "no reason given"
    _assert_no_bytes_in_store(marker.encode("utf-8"))


def test_failing_vacuum_keeps_deletion_and_warns(
    cb: Callboard, ringing: FakeBellhop, monkeypatch: pytest.MonkeyPatch
) -> None:
    ringing.replay("whoami", "whoami.json")
    ringing.replay("send", "send-confirmed.json")
    seed(("enki", "enki"), ("nanna", "sess-nanna"))
    message_id = send(cb, "dm", "nanna", CANARY)
    locker: list[sqlite3.Connection] = []
    real_clean_store = clean_store

    def lock_before_clean(conn: sqlite3.Connection) -> bool:
        other = open_store(store_path(os.environ))
        other.execute("BEGIN IMMEDIATE")
        locker.append(other)
        return real_clean_store(conn)

    monkeypatch.setattr(cli_deletion, "clean_store", lock_before_clean)
    try:
        result = cb("delete", message_id, "--no-reason", "--json")
    finally:
        for conn in locker:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
    assert result.code == 0, result
    data = result.json()
    assert data["deletion"]["reason"] == "no reason given"
    assert data["store_cleaned"] is False
    expected_warning = "the old text may still be in the store's files; run the same command again"
    assert expected_warning in data["warnings"]
    assert expected_warning in result.err
    assert bodies() == [f"[deleted]\nby enki at {CLOCK}: no reason given"]
