# ruff: noqa: S608 — query fragments are fixed; all values are bound.
import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

from callboard.group_store import thread_hidden

_FOLLOWERS = """WITH RECURSIVE tree(id) AS (
  SELECT :thread
  UNION SELECT id FROM messages WHERE thread_id = :thread
  UNION SELECT m.id FROM messages AS m JOIN tree ON m.parent_id = tree.id
), involved(handle) AS (
  SELECT m.sender FROM tree CROSS JOIN messages AS m ON m.id = tree.id
  UNION SELECT x.handle FROM tree CROSS JOIN mentions AS x ON x.message_id = tree.id
)
SELECT c.value AS handle FROM json_each(:candidates) AS c
WHERE coalesce(
  (SELECT f.follows FROM thread_follows AS f WHERE f.thread_id = :thread AND f.handle = c.value),
  :follow_by_default OR c.value IN (SELECT handle FROM involved)
)"""
_ROOT = """WITH RECURSIVE up(id, parent_id, thread_id, depth) AS (
  SELECT m.id, m.parent_id, m.thread_id, 0 FROM messages AS m
  JOIN conversations AS c ON c.id = m.conversation_id
  WHERE m.id = ? AND c.kind IN ('dm', 'group')
  UNION ALL
  SELECT m.id, m.parent_id, m.thread_id, up.depth + 1 FROM messages AS m
  JOIN up ON m.id = up.parent_id WHERE up.thread_id IS NULL
) SELECT coalesce(thread_id, id) AS root FROM up ORDER BY depth DESC LIMIT 1"""
_BLIND = "SELECT c.value AS handle FROM json_each(:candidates) AS c WHERE " + thread_hidden(
    thread=":thread", handle="c.value"
)


def thread_root(conn: sqlite3.Connection, parent_id: str | None) -> str | None:
    if parent_id is None:
        return None
    row = conn.execute(_ROOT, (parent_id,)).fetchone()
    return None if row is None else str(row["root"])


def adopt_parent_thread(conn: sqlite3.Connection, message_id: str, parent_id: str | None) -> None:
    root = thread_root(conn, parent_id)
    if root is None:
        return
    conn.execute(
        "UPDATE messages SET thread_id = coalesce(thread_id, ?) WHERE id = ?", (root, message_id)
    )
    conn.execute("UPDATE messages SET thread_id = ? WHERE thread_id = ?", (root, message_id))
    conn.execute(
        "INSERT INTO thread_follows (thread_id, handle, follows)"
        " SELECT ?, handle, follows FROM thread_follows WHERE thread_id = ?"
        " ON CONFLICT (thread_id, handle) DO NOTHING",
        (root, message_id),
    )
    conn.execute("DELETE FROM thread_follows WHERE thread_id = ?", (message_id,))


def detach_from_thread(conn: sqlite3.Connection, message_id: str) -> None:
    conn.execute(
        "UPDATE messages SET parent_id = NULL, thread_id = NULL WHERE id = ?", (message_id,)
    )


def followers(
    conn: sqlite3.Connection,
    thread_id: str,
    candidates: Collection[str],
    *,
    follow_by_default: bool,
) -> frozenset[str]:
    rows = conn.execute(
        _FOLLOWERS,
        {
            "candidates": json.dumps(sorted(candidates)),
            "thread": thread_id,
            "follow_by_default": follow_by_default,
        },
    )
    return frozenset(row["handle"] for row in rows)


@dataclass(frozen=True)
class ThreadAudience:
    receivers: frozenset[str]
    followers: frozenset[str]

    def rung(self, tagged: Collection[str]) -> list[str]:
        return sorted({*tagged, *self.followers})


def thread_audience(
    conn: sqlite3.Connection,
    thread_id: str | None,
    recipients: Collection[str],
    *,
    tagged: Collection[str],
    follow_by_default: bool,
) -> ThreadAudience:
    if thread_id is None:
        return ThreadAudience(frozenset(recipients), frozenset())
    rows = conn.execute(_BLIND, {"candidates": json.dumps(sorted(recipients)), "thread": thread_id})
    blind = frozenset(row["handle"] for row in rows)
    sighted = [handle for handle in recipients if handle not in blind]
    following = followers(conn, thread_id, sighted, follow_by_default=follow_by_default)
    receivers = following | blind | (frozenset(tagged) & frozenset(recipients))
    return ThreadAudience(receivers, following)


def set_follow(conn: sqlite3.Connection, thread_id: str, handle: str, *, follows: bool) -> None:
    conn.execute(
        "INSERT INTO thread_follows (thread_id, handle, follows) VALUES (?, ?, ?)"
        " ON CONFLICT (thread_id, handle) DO UPDATE SET follows = excluded.follows",
        (thread_id, handle, int(follows)),
    )
