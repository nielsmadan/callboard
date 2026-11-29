import re
from collections.abc import Collection

MENTION = re.compile(r"(?<![\w.@+-])@([a-z0-9][a-z0-9_-]*+)(?![\w@])")
QUALIFIED_MENTION = re.compile(
    r"(?<![\w.@+/-])@((?:[a-z0-9][a-z0-9_-]{0,63}+/)?[a-z0-9][a-z0-9_-]{0,63}+)"
    r"(?![\w@/]|-+[\w@/])"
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
