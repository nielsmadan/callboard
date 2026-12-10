import re
from collections.abc import Collection, Sequence
from typing import Literal

type Broadcast = Literal["all", "here"]

MENTION = re.compile(r"(?<![\w.@+-])@([a-z0-9][a-z0-9_-]*+)(?![\w@])")
QUALIFIED_MENTION = re.compile(
    r"(?<![\w.@+/-])@((?:[a-z0-9][a-z0-9_-]{0,63}+/)?[a-z0-9][a-z0-9_-]{0,63}+)"
    r"(?![\w@/]|-+[\w@/])"
)
BROADCASTS: tuple[Broadcast, ...] = ("all", "here")
CODE = re.compile(
    r"^[ \t]{0,3}(`{3,}|~{3,})[^\n]*(?:\n.*?(?:^[ \t]{0,3}\1|\Z)|\Z)"
    r"|(`{1,2})(?!`)[^\n]*?(?<!`)\2(?!`)",
    re.MULTILINE | re.DOTALL,
)


def _member(captured: str, members: Collection[str]) -> str | None:
    return next((handle for handle in (captured, captured.rstrip("_-")) if handle in members), None)


def mentioned(body: str, members: Collection[str], sender: str) -> tuple[str, ...]:
    found = (_member(match.group(1), members) for match in MENTION.finditer(body))
    unique = dict.fromkeys(handle for handle in found if handle is not None)
    return tuple(handle for handle in unique if handle != sender)


def qualified_mentions(
    body: str, members: Collection[str], sender: str, author_machine: str
) -> tuple[str, ...]:
    handles = (match[1] for match in QUALIFIED_MENTION.finditer(body))
    found = (
        _member(handle if "/" in handle else f"{author_machine}/{handle}", members)
        for handle in handles
    )
    return tuple(
        handle for handle in dict.fromkeys(found) if handle is not None and handle != sender
    )


def broadcast(body: str) -> Broadcast | None:
    prose = CODE.sub(" ", body)
    words = {match[1] for match in QUALIFIED_MENTION.finditer(prose)}
    return next((word for word in BROADCASTS if word in words), None)


def with_broadcast(
    reach: Broadcast | None,
    explicit: Sequence[str],
    *,
    members: Sequence[str],
    sender: str,
    here: Collection[str],
) -> tuple[str, ...]:
    reached = [
        handle for handle in members if reach == "all" or (reach == "here" and handle in here)
    ]
    return tuple(handle for handle in dict.fromkeys([*explicit, *reached]) if handle != sender)
