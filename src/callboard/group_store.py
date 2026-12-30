# ruff: noqa: S608 — query fragments are fixed; all values are bound.
import sqlite3
from dataclasses import dataclass

from callboard.federation_wire import Origin
from callboard.group_wire import MESSAGE_DELETED, MESSAGE_DELETED_UNCONFIRMED, GroupKey
from callboard.models import Delivery

GROUP_POST_JOINS = """
LEFT JOIN group_posts AS g ON g.message_id = m.id
LEFT JOIN group_instances AS i ON i.id = g.instance_id
"""
CALLER_CAN_READ_POST = """
(CASE WHEN i.shared THEN EXISTS (
    SELECT 1 FROM group_post_audience WHERE message_id = m.id AND handle = :caller
) ELSE EXISTS (
    SELECT 1 FROM members WHERE conversation_id = m.conversation_id AND handle = :caller
) END)
"""


def thread_hidden(*, thread: str, handle: str) -> str:
    return f"""(EXISTS (
  SELECT 1 FROM group_posts AS tp JOIN group_instances AS ti ON ti.id = tp.instance_id
  WHERE tp.message_id = {thread} AND ti.shared
) AND NOT EXISTS (
  SELECT 1 FROM group_post_audience AS ta WHERE ta.message_id = {thread} AND ta.handle = {handle}
))"""


VISIBLE_THREAD = (
    "(CASE WHEN m.thread_id IS NOT NULL AND NOT "
    + thread_hidden(thread="m.thread_id", handle=":caller")
    + " THEN m.thread_id END)"
)
_ANCESTORS = """WITH RECURSIVE up(id, root) AS (
  SELECT parent_id, thread_id FROM messages WHERE id = :message
  UNION ALL
  SELECT m.parent_id, up.root FROM messages AS m JOIN up ON m.id = up.id WHERE up.id != up.root
)"""
_UNREACHABLE_ANCESTOR = f"""{_ANCESTORS}
SELECT 1 FROM up WHERE up.id IS NOT NULL AND (
  NOT EXISTS (
    SELECT 1 FROM group_post_audience WHERE message_id = up.id AND handle = :handle
  ) OR EXISTS (
    SELECT 1 FROM federation_deliveries
    WHERE message_id = up.id AND recipient = :handle AND state = 'failed'
  )
) LIMIT 1"""
_DELETED_ANCESTOR = f"""{_ANCESTORS}
SELECT 1 FROM up JOIN federation_deliveries AS d ON d.message_id = up.id AND d.recipient = :handle
WHERE d.state = 'failed' AND d.error IN ('{MESSAGE_DELETED}', '{MESSAGE_DELETED_UNCONFIRMED}')
LIMIT 1"""


def awaits_deleted(conn: sqlite3.Connection, message_id: str, handle: str) -> bool:
    found = conn.execute(_DELETED_ANCESTOR, {"message": message_id, "handle": handle})
    return found.fetchone() is not None


def reaches_thread(conn: sqlite3.Connection, message_id: str, handle: str) -> bool:
    found = conn.execute(_UNREACHABLE_ANCESTOR, {"message": message_id, "handle": handle})
    return found.fetchone() is None


@dataclass(frozen=True)
class GroupInstance:
    key: GroupKey
    conversation_id: str
    remote_open: bool
    retired: bool
    shared: bool = True
    metadata_revision: int = 0


@dataclass(frozen=True)
class Admission:
    revision: int
    active: bool


@dataclass(frozen=True)
class GroupPlacement:
    instance: str
    position: int | None
    submission: Delivery | None


def instance_of(row: sqlite3.Row) -> GroupInstance:
    columns = row.keys()
    return GroupInstance(
        GroupKey(row["home"], row["name"], row["id"], row["version"]),
        row["conversation_id"],
        bool(row["remote_open"]),
        bool(row["retired"]),
        bool(row["shared"]),
        int(row["metadata_revision"]) if "metadata_revision" in columns else 0,
    )


def group_by_id(conn: sqlite3.Connection, instance_id: str) -> GroupInstance | None:
    row = conn.execute("SELECT * FROM group_instances WHERE id = ?", (instance_id,)).fetchone()
    return None if row is None else instance_of(row)


def current_group(conn: sqlite3.Connection, conversation_id: str) -> GroupInstance | None:
    row = conn.execute(
        "SELECT * FROM group_instances WHERE conversation_id = ? ORDER BY version DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    return None if row is None else instance_of(row)


def add_instance(conn: sqlite3.Connection, group: GroupInstance) -> None:
    key = group.key
    conn.execute(
        "INSERT INTO group_instances"
        " (id, conversation_id, home, name, version, remote_open, shared, metadata_revision)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            key.id,
            group.conversation_id,
            key.home,
            key.name,
            key.version,
            int(group.remote_open),
            int(group.shared),
            group.metadata_revision,
        ),
    )


def bump_metadata_revision(conn: sqlite3.Connection, group: GroupInstance) -> int:
    return int(
        conn.execute(
            "UPDATE group_instances SET metadata_revision = metadata_revision + 1"
            " WHERE id = ? RETURNING metadata_revision",
            (group.key.id,),
        ).fetchone()[0]
    )


def set_metadata_revision(conn: sqlite3.Connection, group: GroupInstance, revision: int) -> None:
    conn.execute(
        "UPDATE group_instances SET metadata_revision = ? WHERE id = ?",
        (revision, group.key.id),
    )


def next_position(conn: sqlite3.Connection, group: GroupInstance) -> int:
    return int(
        conn.execute(
            "UPDATE group_instances SET position = position + 1 WHERE id = ? RETURNING position",
            (group.key.id,),
        ).fetchone()[0]
    )


def retire(conn: sqlite3.Connection, group: GroupInstance) -> None:
    conn.execute("UPDATE group_instances SET retired = 1 WHERE id = ?", (group.key.id,))
    conn.execute("UPDATE group_memberships SET active = 0 WHERE instance_id = ?", (group.key.id,))
    conn.execute("DELETE FROM members WHERE conversation_id = ?", (group.conversation_id,))
    conn.execute("UPDATE conversations SET open = 0 WHERE id = ?", (group.conversation_id,))


def share(conn: sqlite3.Connection, group: GroupInstance) -> None:
    conn.execute("UPDATE group_instances SET shared = 1 WHERE id = ?", (group.key.id,))
    import_legacy_posts(conn, group)


def drop_local_posts(conn: sqlite3.Connection, group: GroupInstance) -> None:
    selected = (group.key.id,)
    for statement in (
        "DELETE FROM mentions WHERE message_id IN (SELECT message_id FROM group_posts WHERE instance_id = ?)",
        "DELETE FROM receipts WHERE message_id IN (SELECT message_id FROM group_posts WHERE instance_id = ?)",
        "DELETE FROM attachments WHERE message_id IN (SELECT message_id FROM group_posts WHERE instance_id = ?)",
        "DELETE FROM thread_follows WHERE thread_id IN (SELECT message_id FROM group_posts WHERE instance_id = ?)",
        "DELETE FROM messages WHERE id IN (SELECT message_id FROM group_posts WHERE instance_id = ?)",
    ):
        conn.execute(statement, selected)


def admission(conn: sqlite3.Connection, group: GroupInstance, handle: str) -> Admission | None:
    row = conn.execute(
        """SELECT revision, active FROM group_memberships WHERE instance_id = :id AND handle = :handle
           UNION ALL
           SELECT revision, 0 FROM group_revocations WHERE instance_id = :id AND handle = :handle
           LIMIT 1""",
        {"id": group.key.id, "handle": handle},
    ).fetchone()
    return None if row is None else Admission(row["revision"], bool(row["active"]))


def active_members(
    conn: sqlite3.Connection, group: GroupInstance, *, limit: int, deliverable: bool = False
) -> dict[str, int]:
    rows = conn.execute(
        "SELECT g.handle, g.revision FROM group_memberships g JOIN participants p ON p.handle = g.handle"
        " WHERE g.instance_id = ? AND g.active AND (NOT ? OR p.pruned_at IS NULL)"
        " ORDER BY g.handle LIMIT ?",
        (group.key.id, deliverable, limit),
    )
    return {row["handle"]: row["revision"] for row in rows}


def apply_membership(
    conn: sqlite3.Connection, group: GroupInstance, handle: str, status: Admission, now: str
) -> None:
    conn.execute(
        "DELETE FROM group_revocations WHERE instance_id = ? AND handle = ?", (group.key.id, handle)
    )
    conn.execute(
        """INSERT INTO group_memberships (instance_id, handle, revision, active) VALUES (?, ?, ?, ?)
           ON CONFLICT (instance_id, handle) DO UPDATE
            SET revision = excluded.revision, active = excluded.active""",
        (group.key.id, handle, status.revision, int(status.active)),
    )
    if status.active:
        conn.execute(
            "INSERT INTO members (conversation_id, handle, role, joined_at)"
            " VALUES (?, ?, 'member', ?) ON CONFLICT DO NOTHING",
            (group.conversation_id, handle, now),
        )
    else:
        conn.execute(
            "DELETE FROM members WHERE conversation_id = ? AND handle = ?",
            (group.conversation_id, handle),
        )


def remember_revocation(
    conn: sqlite3.Connection, group: GroupInstance, handle: str, revision: int
) -> None:
    conn.execute(
        """INSERT INTO group_revocations (instance_id, handle, revision) VALUES (?, ?, ?)
           ON CONFLICT (instance_id, handle) DO UPDATE SET revision = excluded.revision""",
        (group.key.id, handle, revision),
    )


def admit_post(conn: sqlite3.Connection, message_id: str, audience: dict[str, int]) -> None:
    conn.executemany(
        "INSERT INTO group_audience (message_id, handle, revision) VALUES (?, ?, ?)"
        " ON CONFLICT DO NOTHING",
        [(message_id, handle, revision) for handle, revision in audience.items()],
    )


def admitted(conn: sqlite3.Connection, message_id: str, handle: str) -> bool:
    return audience_revision(conn, message_id, handle) is not None


def audience_revision(conn: sqlite3.Connection, message_id: str, handle: str) -> int | None:
    row = conn.execute(
        "SELECT revision FROM group_post_audience WHERE message_id = ? AND handle = ?",
        (message_id, handle),
    ).fetchone()
    return None if row is None else int(row["revision"])


def placement(conn: sqlite3.Connection, message_id: str) -> GroupPlacement | None:
    row = conn.execute("SELECT * FROM group_posts WHERE message_id = ?", (message_id,)).fetchone()
    if row is None:
        return None
    delivery = None if row["submission"] is None else Delivery(row["submission"], row["error"])
    return GroupPlacement(row["instance_id"], row["position"], delivery)


def remember_post(
    conn: sqlite3.Connection, message_id: str, group_id: str, position: int | None
) -> None:
    conn.execute(
        "INSERT INTO group_posts (message_id, instance_id, position, submission) VALUES (?, ?, ?, ?)",
        (message_id, group_id, position, "queued" if position is None else None),
    )


def accept_post(
    conn: sqlite3.Connection, message_id: str, position: int, parent_id: str | None
) -> None:
    conn.execute(
        "UPDATE group_posts SET position = ?, error = NULL,"
        " submission = CASE WHEN submission IS NULL THEN NULL ELSE 'received' END"
        " WHERE message_id = ?",
        (position, message_id),
    )
    conn.execute(
        "UPDATE messages SET parent_id = coalesce(parent_id, ?) WHERE id = ?",
        (parent_id, message_id),
    )
    conn.execute("DELETE FROM federation_outbox WHERE submission = ?", (message_id,))


def import_legacy_posts(conn: sqlite3.Connection, group: GroupInstance) -> None:
    conn.execute(
        "INSERT INTO observer_messages (message_id)"
        " SELECT message_id FROM group_posts WHERE instance_id = ?"
        " ON CONFLICT (message_id) DO UPDATE SET revision = excluded.revision",
        (group.key.id,),
    )
    conn.execute(
        "INSERT INTO group_posts (message_id, instance_id, position)"
        " SELECT m.id, ?, m.seq FROM messages AS m"
        " WHERE m.conversation_id = ? AND NOT EXISTS"
        " (SELECT 1 FROM group_posts AS g WHERE g.message_id = m.id)",
        (group.key.id, group.conversation_id),
    )
    conn.execute(
        "UPDATE group_instances SET legacy_through = coalesce(("
        " SELECT max(position) FROM group_posts WHERE instance_id = ?), 0) WHERE id = ?",
        (group.key.id, group.key.id),
    )
    conn.execute(
        "INSERT INTO group_legacy_members (instance_id, handle, revision)"
        " SELECT a.instance_id, a.handle, a.revision FROM group_memberships AS a"
        " JOIN group_instances AS i ON i.id = a.instance_id"
        " WHERE a.instance_id = ? AND a.active AND i.legacy_through > 0",
        (group.key.id,),
    )
    conn.execute(
        "UPDATE group_instances SET position = max(position, legacy_through) WHERE id = ?",
        (group.key.id,),
    )


def prior_change(conn: sqlite3.Connection, origin: Origin) -> str | None:
    row = conn.execute(
        "SELECT fingerprint FROM group_changes WHERE machine = ? AND wire_id = ?",
        (origin.machine, origin.id),
    ).fetchone()
    return None if row is None else str(row[0])


def record_change(conn: sqlite3.Connection, origin: Origin, digest: str) -> None:
    conn.execute(
        "INSERT INTO group_changes (machine, wire_id, fingerprint) VALUES (?, ?, ?)",
        (origin.machine, origin.id, digest),
    )


def position_used(conn: sqlite3.Connection, group_id: str, position: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM group_posts WHERE instance_id = ? AND position = ?", (group_id, position)
        ).fetchone()
        is not None
    )
