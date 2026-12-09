import pytest

from helpers import Callboard, chat_scenario, rows, seed

pytestmark = pytest.mark.usefixtures("ringing")


def post(cb: Callboard, sender: str, text: str, *extra: str) -> str:
    result = cb("--as", sender, "group", "send", "ops", text, *extra, "--json")
    assert result.code == 0, result.err
    sent: str = result.json()["message"]["id"]
    return sent


@pytest.fixture
def tree(cb: Callboard) -> dict[str, str]:
    chat_scenario(cb)
    root = post(cb, "enki", "root")
    child = post(cb, "nanna", "child", "--reply-to", root)
    other = post(cb, "enki", "unrelated")
    grandchild = post(cb, "niels", "grandchild", "--reply-to", child)
    sibling = post(cb, "enki", "sibling", "--reply-to", root)
    return {
        "root": root,
        "child": child,
        "other": other,
        "grandchild": grandchild,
        "sibling": sibling,
    }


@pytest.mark.parametrize("start", ["root", "child", "grandchild", "sibling"])
def test_every_message_of_a_tree_gives_the_same_thread_in_order(
    cb: Callboard, tree: dict[str, str], start: str
) -> None:
    result = cb("--as", "nanna", "thread", tree[start], "--json")
    assert result.code == 0, result.err
    payload = result.json()
    assert payload["root"] == tree["root"]
    assert payload["ref"] == "group:ops"
    assert [item["id"] for item in payload["messages"]] == [
        tree["root"],
        tree["child"],
        tree["grandchild"],
        tree["sibling"],
    ]


def test_a_thread_prints_like_history(cb: Callboard, tree: dict[str, str]) -> None:
    out = cb("--as", "nanna", "thread", tree["sibling"]).out
    assert [line.split()[0] for line in out.splitlines()] == [
        tree["root"],
        tree["child"],
        tree["grandchild"],
        tree["sibling"],
        "following",
    ]
    assert f"nanna (reply to {tree['root']}): child" in out
    assert out.splitlines()[-1] == f"following thread {tree['root']}"


def _unread(recipient: str) -> list[str]:
    return [
        message_id
        for (message_id,) in rows(
            "SELECT message_id FROM receipts WHERE recipient = ? AND read_at IS NULL ORDER BY 1",
            recipient,
        )
    ]


def test_a_thread_marks_its_messages_read_for_the_caller(
    cb: Callboard, tree: dict[str, str]
) -> None:
    assert _unread("enki") == ["cb_000000000003", tree["child"], tree["grandchild"]]
    assert cb("--as", "enki", "thread", tree["child"], "--peek").code == 0
    assert _unread("enki") == ["cb_000000000003", tree["child"], tree["grandchild"]]
    assert cb("--as", "enki", "thread", tree["child"]).code == 0
    assert _unread("enki") == ["cb_000000000003"]


def test_a_non_member_cannot_read_a_thread(cb: Callboard, tree: dict[str, str]) -> None:
    seed(("utu", "utu"))
    result = cb("--as", "utu", "thread", tree["root"], "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "not_a_member")


def test_an_unknown_message_is_not_found(cb: Callboard, tree: dict[str, str]) -> None:
    result = cb("--as", "nanna", "thread", "cb_0123456789ab", "--json")
    assert (result.code, result.json()["error"]["code"]) == (3, "message_not_found")
