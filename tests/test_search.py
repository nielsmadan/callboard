import shlex
from pathlib import Path
from typing import Any

import pytest

from callboard.config import Config
from callboard.models import SCREENING_SUBJECT_WARNING, SCREENING_WARNING
from callboard.security import ScreenResult
from helpers import Callboard, FakeBellhop, rows, seed

pytestmark = pytest.mark.usefixtures("ringing")

FLAG = "FLAGME"


@pytest.fixture(autouse=True)
def people(monkeypatch: pytest.MonkeyPatch) -> None:
    seed(("enki", "enki"), ("nanna", "sess-nanna"), ("utu", "utu"), ("niels", None))

    def score(_config: Config, subject: str | None, body: str, *_args: object) -> ScreenResult:
        flagged = FLAG in body or FLAG in (subject or "")
        return ScreenResult("flag", "test/model", 0.7) if flagged else ScreenResult("allow")

    monkeypatch.setattr("callboard.cli.context.screen", score)


def send(cb: Callboard, *argv: str, clock: str = "2026-12-01T10:00:00Z") -> str:
    result = cb(*argv, "--json", clock=clock)
    assert result.code == 0, result.err
    message_id: str = result.json()["message"]["id"]
    return message_id


def matches(cb: Callboard, handle: str, *argv: str) -> list[dict[str, Any]]:
    result = cb("--as", handle, "search", *argv, "--json")
    assert result.code == 0, result.err
    found: list[dict[str, Any]] = result.json()["matches"]
    return found


def ids(cb: Callboard, handle: str, *argv: str) -> list[str]:
    return [match["message_id"] for match in matches(cb, handle, *argv)]


def mail(cb: Callboard, subject: str, body: str) -> tuple[str, str]:
    result = cb(
        "--as", "enki", "mail", "send", "--to", "nanna", "--subject", subject, body, "--json"
    )
    assert result.code == 0, result.err
    sent = result.json()["message"]
    return sent["conversation"], sent["id"]


def test_matching_is_literal_and_ignores_unicode_case(cb: Callboard) -> None:
    percent = send(cb, "--as", "enki", "dm", "nanna", "rollout at 100% done")
    send(cb, "--as", "enki", "dm", "nanna", "rollout at 1000 done")
    snake = send(cb, "--as", "enki", "dm", "nanna", "rename to snake_case")
    send(cb, "--as", "enki", "dm", "nanna", "rename to snakeXcase")
    street = send(cb, "--as", "enki", "dm", "nanna", "Die Straße ist gesperrt")
    school = send(cb, "--as", "enki", "dm", "nanna", "rendez-vous à l'École")

    assert ids(cb, "nanna", "100%") == [percent]
    assert ids(cb, "nanna", "e_c") == [snake]
    assert ids(cb, "nanna", "STRASSE") == [street]
    assert ids(cb, "nanna", "école") == [school]


def test_a_match_names_the_message_and_the_conversation_from_the_callers_side(
    cb: Callboard,
) -> None:
    sent = send(cb, "--as", "enki", "dm", "nanna", "we decided to ship on friday")

    [match] = matches(cb, "nanna", "decided")

    assert match == {
        "message_id": sent,
        "conversation_id": "dm:enki:nanna",
        "ref": "@enki",
        "sender": "enki",
        "created_at": "2026-12-01T10:00:00Z",
        "subject": None,
        "preview": "we decided to ship on friday",
        "archived": False,
    }
    assert cb("--as", "nanna", "search", "decided").out == (
        f"{sent}  2026-12-01T10:00:00Z  @enki  enki: we decided to ship on friday\n"
    )


def test_previews_are_one_bounded_line(cb: Callboard) -> None:
    send(cb, "--as", "enki", "dm", "nanna", "needle\n" + "x" * 300)

    [match] = matches(cb, "nanna", "needle")

    assert match["preview"] == "needle\\n" + "x" * 131 + "…"


def test_a_preview_is_a_window_around_the_first_match(cb: Callboard) -> None:
    send(cb, "--as", "enki", "dm", "nanna", "a" * 300 + " NEEDLE " + "b" * 300)
    send(cb, "--as", "enki", "dm", "nanna", "a" * 300 + " Straße " + "b" * 300)

    [needle, strasse] = matches(cb, "nanna", "needle") + matches(cb, "nanna", "STRASSE")

    assert needle["preview"] == "…" + "a" * 29 + " NEEDLE " + "b" * 101 + "…"
    assert strasse["preview"] == "…" + "a" * 29 + " Straße " + "b" * 101 + "…"
    assert len(needle["preview"]) == 140


def test_a_match_near_the_end_keeps_a_full_preview(cb: Callboard) -> None:
    send(cb, "--as", "enki", "dm", "nanna", "a" * 140 + "NEEDLE")

    [match] = matches(cb, "nanna", "needle")

    assert match["preview"] == "…" + "a" * 133 + "NEEDLE"


def test_a_short_body_and_a_subject_match_keep_the_start_of_the_body(cb: Callboard) -> None:
    send(cb, "--as", "enki", "dm", "nanna", "short needle body")
    mail(cb, "Needle subject", "x" * 300)

    [subject, short] = matches(cb, "nanna", "needle")

    assert short["preview"] == "short needle body"
    assert subject["preview"] == "x" * 139 + "…"


@pytest.mark.parametrize(
    ("body", "query", "before", "shown"),
    [
        ("a" * 300 + "end\nstart" + "b" * 300, "END\nstart", "a" * 30, "end\\nstart"),
        ("a" * 300 + "end\tstart" + "b" * 300, "d\ts", "a" * 28 + "en", "d\\tstart"),
        (
            "end\\nstart" + "a" * 300 + "end\nstart" + "b" * 300,
            "end\nstart",
            "a" * 30,
            "end\\nstart",
        ),
        (
            "end\nstart" + "a" * 300 + "end\\nstart" + "b" * 300,
            "end\\nstart",
            "a" * 30,
            "end\\nstart",
        ),
        ("x\note" + "a" * 300 + "note" + "b" * 300, "NOTE", "a" * 30, "note"),
        ("\u0085\n\t" + "ß" * 300 + "Straße" + "b" * 300, "STRASSE", "ß" * 30, "Straße"),
        ("a" * 300 + "\n\t" + "needle" + "b" * 300, "needle", "a" * 26 + "\\n\\t", "needle"),
    ],
    ids=[
        "line-break",
        "tab",
        "line-break-after-literal-escape",
        "literal-escape-after-line-break",
        "plain-query-after-lookalike",
        "casefold-expansion-after-escapes",
        "escapes-inside-the-context",
    ],
)
def test_a_preview_follows_the_match_in_the_stored_text(
    cb: Callboard, body: str, query: str, before: str, shown: str
) -> None:
    send(cb, "--as", "enki", "dm", "nanna", body)

    [match] = matches(cb, "nanna", query)

    lead = f"…{before}{shown}"
    assert match["preview"] == lead + "b" * (139 - len(lead)) + "…"
    assert cb("--as", "nanna", "search", query).out.endswith(f"  enki: {match['preview']}\n")


def test_a_subject_match_ignores_an_escape_lookalike_in_the_body(cb: Callboard) -> None:
    mail(cb, "Release note", "a" * 200 + "\note" + "b" * 300)

    [match] = matches(cb, "nanna", "note")

    assert match["preview"] == "a" * 139 + "…"
    assert cb("--as", "nanna", "search", "note").out.endswith(f"  enki: {match['preview']}\n")


def _unused(*_args: object, **_kwargs: object) -> object:
    raise AssertionError("built the view that is not printed")


def test_search_builds_only_the_requested_view(
    cb: Callboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(cb, "--as", "enki", "dm", "nanna", "needle one")
    send(cb, "--as", "enki", "dm", "nanna", "needle two")
    argv = ("--as", "nanna", "search", "needle", "--limit", "1")

    with monkeypatch.context() as patch:
        patch.setattr("callboard.cli.reading.search_json", _unused)
        text = cb(*argv)
    assert (text.code, len(text.out.splitlines())) == (0, 2)
    assert "enki: needle two\nolder messages: callboard " in text.out

    with monkeypatch.context() as patch:
        patch.setattr("callboard.cli.reading.search_lines", _unused)
        found = cb(*argv, "--json")
    assert [match["preview"] for match in found.json()["matches"]] == ["needle two"]
    assert found.json()["more"] is True


def test_filters_intersect(cb: Callboard, tmp_path: Path) -> None:
    attachment = tmp_path / "notes.txt"
    attachment.write_text("notes")
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    early = "2026-11-30T23:59:59Z"
    late = "2026-12-02T00:00:00Z"
    send(cb, "--as", "enki", "group", "send", "ops", "deploy early", clock=early)
    wanted = send(cb, "--as", "enki", "group", "send", "ops", "deploy now", "--attach", "notes.txt")
    send(cb, "--as", "enki", "group", "send", "ops", "deploy plain")
    send(cb, "--as", "nanna", "group", "send", "ops", "deploy too", "--attach", "notes.txt")
    send(
        cb,
        "--as",
        "enki",
        "group",
        "send",
        "ops",
        "deploy late",
        "--attach",
        "notes.txt",
        clock=late,
    )
    send(cb, "--as", "enki", "dm", "nanna", "deploy dm", "--attach", "notes.txt")

    found = ids(
        cb,
        "nanna",
        "deploy",
        "--in",
        "group:ops",
        "--from",
        "enki",
        "--since",
        "2026-12-01",
        "--before",
        "2026-12-02",
        "--has-attachment",
    )

    assert found == [wanted]
    assert len(ids(cb, "nanna", "deploy", "--since", "2026-12-01")) == 5
    assert len(ids(cb, "nanna", "deploy", "--before", "2026-12-02")) == 5
    assert len(ids(cb, "nanna", "deploy", "--in", "@enki")) == 1


def test_newest_first_and_limit_keeps_the_newest_even_on_equal_times(cb: Callboard) -> None:
    sent = [send(cb, "--as", "enki", "dm", "nanna", f"tick {number}") for number in range(4)]

    assert ids(cb, "nanna", "tick") == sent[::-1]
    assert ids(cb, "nanna", "tick", "--limit", "2") == [sent[3], sent[2]]


def test_flagged_bodies_never_match_and_do_not_use_up_the_limit(cb: Callboard) -> None:
    clean = send(cb, "--as", "enki", "dm", "nanna", "status report")
    send(cb, "--as", "enki", "dm", "nanna", f"status report {FLAG}")

    assert ids(cb, "nanna", "status", "--limit", "1") == [clean]
    assert ids(cb, "nanna", FLAG.lower()) == []


def test_a_mail_subject_matches_its_first_message_only(cb: Callboard) -> None:
    thread, root = mail(cb, "Release plan", "see the notes")
    send(cb, "--as", "nanna", "mail", "reply", root, "looks good")

    [match] = matches(cb, "nanna", "release PLAN")

    assert (match["message_id"], match["conversation_id"]) == (root, thread)
    assert (match["subject"], match["preview"]) == ("Release plan", "see the notes")
    assert (
        f"{thread} (Release plan)  enki: see the notes" in cb("--as", "nanna", "search", "plan").out
    )


def test_a_flagged_reply_hides_the_subject_but_keeps_the_clean_root(cb: Callboard) -> None:
    thread, root = mail(cb, "secret plan", "the clean body")
    send(cb, "--as", "nanna", "mail", "reply", root, f"bad {FLAG} reply")

    assert matches(cb, "nanna", "secret") == []
    [match] = matches(cb, "nanna", "clean body")
    assert (match["message_id"], match["subject"], match["subject_flagged"]) == (root, None, True)
    text = cb("--as", "nanna", "search", "clean body").out
    assert f"{thread} ({SCREENING_SUBJECT_WARNING})  enki: the clean body" in text
    assert "secret" not in cb("--as", "nanna", "search", "clean body", "--json").out
    assert SCREENING_WARNING not in text


def test_only_conversations_the_caller_belongs_to_are_searched(
    cb: Callboard, ringing: FakeBellhop
) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna").code == 0
    assert cb("--as", "enki", "group", "create", "lobby", "--open").code == 0
    send(cb, "--as", "enki", "group", "send", "ops", "private decision")
    lobby = send(cb, "--as", "enki", "group", "send", "lobby", "public decision")
    send(cb, "--as", "enki", "dm", "nanna", "dm decision")
    snapshot = "SELECT message_id, recipient, read_at, ping_state FROM receipts ORDER BY 1, 2"
    before, calls = rows(snapshot), len(ringing.calls())

    assert ids(cb, "utu", "decision") == []
    assert ids(cb, "utu", "decision", "--in", "group:ops") == []
    assert ids(cb, "utu", "decision", "--in", "group:nowhere") == []
    assert ids(cb, "utu", "decision", "--in", "@nanna") == []
    assert cb("--as", "utu", "group", "join", "lobby").code == 0
    assert ids(cb, "utu", "decision") == [lobby]
    assert len(ids(cb, "nanna", "decision")) == 2
    assert (rows(snapshot), len(ringing.calls())) == (before, calls)


def test_archiving_hides_matches_until_asked_or_restored(cb: Callboard) -> None:
    sent = send(cb, "--as", "enki", "dm", "nanna", "archived decision")

    assert cb("--as", "niels", "archive", "dm:enki:nanna").code == 0
    assert ids(cb, "nanna", "decision") == []
    [match] = matches(cb, "nanna", "decision", "--include-archived")
    assert (match["message_id"], match["archived"]) == (sent, True)
    assert (
        "@enki (archived)  enki:"
        in cb("--as", "nanna", "search", "decision", "--include-archived").out
    )
    assert cb("--as", "niels", "restore", "dm:enki:nanna").code == 0
    assert ids(cb, "nanna", "decision") == [sent]


def test_naming_an_archived_conversation_searches_it(cb: Callboard) -> None:
    sent = send(cb, "--as", "enki", "dm", "nanna", "archived decision")
    other = send(cb, "--as", "utu", "dm", "nanna", "archived decision")
    assert cb("--as", "niels", "archive", "dm:enki:nanna").code == 0

    [match] = matches(cb, "nanna", "decision", "--in", "@enki")

    assert (match["message_id"], match["archived"]) == (sent, True)
    assert ids(cb, "nanna", "decision") == [other]
    assert ids(cb, "utu", "decision", "--in", "@enki") == []


def test_no_matches_says_so(cb: Callboard) -> None:
    assert cb("--as", "nanna", "search", "anything") == (0, "no matches\n", "")


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["  "], "empty search; pass the text to find"),
        (["x", "--since", "2026-12-02", "--before", "2026-12-01"], "--since 2026-12-02 must be"),
        (["x", "--since", "2026-12-01", "--before", "2026-12-01"], "--since 2026-12-01 must be"),
        (["x", "--since", "2026-02-30"], "must be a UTC date as YYYY-MM-DD"),
        (["x", "--before", "20261201"], "must be a UTC date as YYYY-MM-DD"),
        (["x", "--in", "cb_0123456789ab"], "--in: 'cb_0123456789ab' is not a conversation"),
        (["x", "--in", "ops"], "--in: 'ops' is not a conversation"),
        (["x", "--limit", "0"], "must be an integer from 1 to 500"),
        (["x", "--limit", "501"], "must be an integer from 1 to 500"),
        (["x", "--after", "ops"], "must be a message id as cb_"),
        (["x", "--before", "cb_12345"], "must be a message id as cb_"),
    ],
)
def test_malformed_searches_are_usage_errors(cb: Callboard, argv: list[str], message: str) -> None:
    result = cb("--as", "nanna", "search", *argv)
    assert (result.code, result.out) == (2, "")
    assert message in result.err


def test_a_query_starting_with_a_dash_points_at_the_double_dash(cb: Callboard) -> None:
    result = cb("--as", "nanna", "search", "--force")
    assert (result.code, "callboard search -- -x" in result.err) == (2, True)
    send(cb, "--as", "enki", "dm", "nanna", "use --force sparingly")
    assert "use --force sparingly" in cb("--as", "nanna", "search", "--", "--force").out


def test_an_unknown_flag_after_known_flags_gets_the_dash_hint(cb: Callboard) -> None:
    result = cb("--as", "nanna", "search", "--limit=5", "--force")
    assert (result.code, "callboard search -- -x" in result.err) == (2, True)


def test_a_known_flag_alone_is_a_search_without_a_query(cb: Callboard) -> None:
    sent = send(cb, "--as", "enki", "dm", "nanna", "anything at all")
    assert ids(cb, "nanna", "--limit=5") == [sent]


def test_search_needs_a_known_caller(cb: Callboard) -> None:
    result = cb("--as", "stranger", "search", "x", "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "unknown_handle")


def test_without_a_query_the_newest_messages_come_first_from_the_start_of_the_body(
    cb: Callboard,
) -> None:
    first = send(cb, "--as", "enki", "dm", "nanna", "first " + "x" * 300)
    second = send(cb, "--as", "utu", "dm", "nanna", "second")
    send(cb, "--as", "enki", "dm", "nanna", f"{FLAG} hidden")
    _, mail_id = mail(cb, "plan", "mail body")

    found = matches(cb, "nanna")

    assert [item["message_id"] for item in found] == [mail_id, second, first]
    assert found[-1]["preview"] == "first " + "x" * 133 + "…"
    assert matches(cb, "nanna", "--limit", "1")[0]["message_id"] == found[0]["message_id"]


def test_without_a_query_archived_conversations_stay_out(cb: Callboard) -> None:
    kept = send(cb, "--as", "utu", "dm", "nanna", "kept")
    send(cb, "--as", "enki", "dm", "nanna", "archived")
    assert cb("--as", "niels", "archive", "dm:enki:nanna").code == 0
    assert ids(cb, "nanna") == [kept]


def test_mentions_alone_finds_group_posts_that_tag_the_handle(cb: Callboard) -> None:
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu").code == 0
    tagged = send(cb, "--as", "enki", "group", "send", "ops", "@utu look")
    send(cb, "--as", "enki", "group", "send", "ops", "plain")
    assert ids(cb, "nanna", "--mentions", "utu") == [tagged]


def test_search_pages_backwards_and_forwards(cb: Callboard) -> None:
    sent = [send(cb, "--as", "enki", "dm", "nanna", f"note {n}") for n in range(5)]

    page = cb("--as", "nanna", "search", "note", "--limit", "2", "--json").json()
    assert ([m["message_id"] for m in page["matches"]], page["more"]) == (sent[:2:-1], True)

    hint = cb("--as", "nanna", "search", "note", "--limit", "2").out.splitlines()[-1]
    assert hint == f"older messages: callboard --as nanna search note --limit 2 --before {sent[3]}"

    ahead = cb("--as", "nanna", "search", "note", "--after", sent[1], "--limit", "2")
    assert ahead.out.splitlines()[-1] == (
        f"newer messages: callboard --as nanna search note --limit 2 --after {sent[3]}"
    )
    last = cb("--as", "nanna", "search", "note", "--after", sent[2], "--json").json()
    assert ([m["message_id"] for m in last["matches"]], last["more"]) == (sent[:2:-1], False)


def test_a_bound_in_a_conversation_the_caller_is_not_in_is_refused(cb: Callboard) -> None:
    other = send(cb, "--as", "enki", "dm", "utu", "private")
    result = cb("--as", "nanna", "search", "--before", other, "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "not_a_member")


def follow(cb: Callboard, out: str) -> list[str]:
    hint = out.splitlines()[-1].split(": ", 1)[1]
    result = cb(*shlex.split(hint)[1:])
    assert result.code == 0, result.err
    return [line.split()[0] for line in result.out.splitlines() if line.startswith("cb_")]


def test_a_hint_repeats_every_search_flag_and_quotes_the_query(
    cb: Callboard, tmp_path: Path
) -> None:
    (tmp_path / "notes.txt").write_text("notes")
    assert cb("--as", "enki", "group", "create", "ops", "--members", "nanna,utu").code == 0
    root = send(cb, "--as", "utu", "group", "send", "ops", "start")
    replies = [
        send(
            cb,
            "--as",
            "enki",
            "group",
            "send",
            "ops",
            f"two words @nanna {n}",
            "--reply-to",
            root,
            "--attach",
            "notes.txt",
        )
        for n in range(2)
    ]
    out = cb(
        "--as",
        "nanna",
        "search",
        "two words",
        "--in",
        "group:ops",
        "--since",
        "2026-12-01",
        "--from",
        "enki",
        "--mentions",
        "nanna",
        "--replies-to",
        "utu",
        "--has-attachment",
        "--include-archived",
        "--limit",
        "1",
    ).out
    assert out.splitlines()[-1] == (
        "older messages: callboard --as nanna search 'two words' --in group:ops"
        " --since 2026-12-01 --from enki --mentions nanna --replies-to utu --has-attachment"
        f" --include-archived --limit 1 --before {replies[1]}"
    )
    assert follow(cb, out) == replies[:1]


def test_a_hint_for_a_query_starting_with_a_dash_ends_with_the_double_dash(
    cb: Callboard,
) -> None:
    sent = [send(cb, "--as", "enki", "dm", "nanna", f"-x flag {n}") for n in range(2)]
    out = cb("--as", "nanna", "search", "--limit", "1", "--", "-x").out
    assert out.splitlines()[-1] == (
        f"older messages: callboard --as nanna search --limit 1 --before {sent[1]} -- -x"
    )
    assert follow(cb, out) == sent[:1]
