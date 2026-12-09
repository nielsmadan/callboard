import json
import sqlite3
from collections.abc import Sequence
from typing import NamedTuple

from callboard.errors import CallboardError
from callboard.models import (
    DEFAULT_ATTENTION,
    Attention,
    Conversation,
    GroupInfo,
    ListedGroup,
    NewGroup,
    Participant,
    attention_level,
)
from callboard.refs import dm_id, ref_of
from callboard.store import addressable_participant, has_aliases, read_transaction, write

DESCRIPTION_LIMIT = 1_000


def conversation_of(row: sqlite3.Row) -> Conversation:
    columns = row.keys()
    return Conversation(
        row["id"],
        row["kind"],
        row["name"],
        row["subject"],
        row["project"],
        row["created_by"],
        row["created_at"],
        "subject_flagged" in columns and bool(row["subject_flagged"]),
        "archived" in columns and bool(row["archived"]),
        row["description"] if "description" in columns else None,
    )


def conversation(conn: sqlite3.Connection, conversation_id: str) -> Conversation | None:
    row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    return None if row is None else conversation_of(row)


def canonical_id(conn: sqlite3.Connection, conversation_id: str) -> str:
    if conversation(conn, conversation_id) is not None or not has_aliases(conn):
        return conversation_id
    return _reserved(conn, conversation_id) or conversation_id


def group_id(conn: sqlite3.Connection, name: str) -> str:
    return canonical_id(conn, f"group:{name}")


def aliases_of(
    conn: sqlite3.Connection, conversation_ids: Sequence[str]
) -> dict[str, tuple[str, ...]]:
    found: dict[str, list[str]] = {conversation_id: [] for conversation_id in conversation_ids}
    if not has_aliases(conn):
        return dict.fromkeys(found, ())
    rows = conn.execute(
        "SELECT alias, conversation_id FROM conversation_aliases"
        " WHERE conversation_id IN (SELECT value FROM json_each(?)) ORDER BY alias",
        (json.dumps(list(found)),),
    )
    for row in rows:
        found[row[1]].append(row[0])
    return {conversation_id: tuple(aliases) for conversation_id, aliases in found.items()}


def members(conn: sqlite3.Connection, conversation_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT handle FROM members WHERE conversation_id = ? ORDER BY handle", (conversation_id,)
    )
    return [row["handle"] for row in rows]


def active_members(conn: sqlite3.Connection, conversation_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT m.handle FROM members m JOIN participants p ON p.handle = m.handle"
        " WHERE m.conversation_id = ? AND p.pruned_at IS NULL ORDER BY m.handle",
        (conversation_id,),
    )
    return [row["handle"] for row in rows]


def require_member(
    conn: sqlite3.Connection, conversation_id: str, handle: str, shown: str | None = None
) -> Conversation:
    ref = ref_of(shown or conversation_id, handle)
    found = conversation(conn, conversation_id)
    if found is None:
        raise CallboardError(f"no conversation {ref}", code="conversation_not_found")
    if handle not in members(conn, conversation_id):
        raise CallboardError(f"'{handle}' is not a member of {ref}", code="not_a_member")
    return found


def require_participant(conn: sqlite3.Connection, handle: str) -> Participant:
    found = addressable_participant(conn, handle)
    if found is None:
        raise CallboardError(f"no participant '{handle}'", code="unknown_handle")
    return found


def set_archived(conn: sqlite3.Connection, conversation_id: str, *, archived: bool) -> None:
    with write(conn):
        updated = conn.execute(
            "UPDATE conversations SET archived = ? WHERE id = ?", (int(archived), conversation_id)
        )
    if updated.rowcount == 0:
        raise CallboardError(
            f"no conversation {conversation_id}; callboard admin conversations"
            " --include-archived lists them",
            code="conversation_not_found",
        )


def list_groups(
    conn: sqlite3.Connection, caller: str, *, project: str | None, include_archived: bool
) -> list[ListedGroup]:
    rows = conn.execute(
        "SELECT c.*,"
        " EXISTS (SELECT 1 FROM members m WHERE m.conversation_id = c.id AND m.handle = ?)"
        " AS joined FROM conversations c WHERE c.kind = 'group' AND (c.open = 1 OR"
        " EXISTS (SELECT 1 FROM members m WHERE m.conversation_id = c.id AND m.handle = ?))"
        " AND (? IS NULL OR c.project = ?) AND (? OR c.archived = 0) ORDER BY c.name, c.id",
        (caller, caller, project, project, include_archived),
    ).fetchall()
    return [
        ListedGroup(conversation_of(row), bool(row["open"]), bool(row["joined"])) for row in rows
    ]


def list_conversations(
    conn: sqlite3.Connection, caller: str, *, include_archived: bool
) -> list[Conversation]:
    rows = conn.execute(
        "SELECT c.* FROM conversations c JOIN members m ON m.conversation_id = c.id"
        " WHERE m.handle = ? AND c.kind IN ('dm', 'group', 'mail') AND (? OR c.archived = 0)"
        " ORDER BY c.kind, c.id",
        (caller, include_archived),
    ).fetchall()
    return [conversation_of(row) for row in rows]


def require_participants(conn: sqlite3.Connection, handles: Sequence[str]) -> None:
    unknown = [handle for handle in handles if addressable_participant(conn, handle) is None]
    if unknown:
        raise CallboardError(
            f"no participant {', '.join(repr(handle) for handle in unknown)}",
            code="unknown_handle",
        )


def ensure_dm(conn: sqlite3.Connection, sender: str, recipient: str, now: str) -> str:
    conversation_id = dm_id(sender, recipient)
    conn.execute(
        "INSERT INTO conversations (id, kind, created_by, created_at) VALUES (?, 'dm', ?, ?)"
        " ON CONFLICT (id) DO NOTHING",
        (conversation_id, sender, now),
    )
    conn.executemany(
        "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, 'member', ?)"
        " ON CONFLICT (conversation_id, handle) DO NOTHING",
        [(conversation_id, handle, now) for handle in sorted({sender, recipient})],
    )
    return conversation_id


def clean_text(raw: str | None, noun: str, limit: int) -> str | None:
    text = (raw or "").strip()
    if len(text) > limit:
        raise CallboardError(
            f"{noun} is {len(text)} characters; the limit is {limit}", code="usage"
        )
    return text or None


def clean_description(description: str | None) -> str | None:
    return clean_text(description, "description", DESCRIPTION_LIMIT)


def _reserved(conn: sqlite3.Connection, conversation_id: str) -> str | None:
    row = conn.execute(
        "SELECT conversation_id FROM conversation_aliases WHERE alias = ?", (conversation_id,)
    ).fetchone()
    return None if row is None else str(row[0])


def _name_taken(conversation_id: str) -> CallboardError:
    return CallboardError(f"{conversation_id} already exists", code="group_exists")


def _name_reserved(name: str) -> CallboardError:
    return CallboardError(
        f"name '{name}' belongs to a renamed group; choose another name", code="group_exists"
    )


def require_free_name(conn: sqlite3.Connection, name: str) -> None:
    conversation_id = f"group:{name}"
    if conversation(conn, conversation_id) is not None:
        raise _name_taken(conversation_id)
    if _reserved(conn, conversation_id) is not None:
        raise _name_reserved(name)


def create_group(
    conn: sqlite3.Connection,
    group: NewGroup,
    creator: str,
    handles: Sequence[str],
    now: str,
    *,
    reuse: bool = False,
) -> Conversation:
    everyone = sorted({creator, *handles})
    require_participants(conn, everyone)
    created = define_group(conn, group, creator, now, reuse=reuse)
    conn.executemany(
        "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, 'member', ?)",
        [(created.id, handle, now) for handle in everyone],
    )
    return created


def define_group(
    conn: sqlite3.Connection, group: NewGroup, creator: str, now: str, *, reuse: bool
) -> Conversation:
    conversation_id = f"group:{group.name}"
    description = clean_description(group.description)
    if not reuse:
        require_free_name(conn, group.name)
    conn.execute(
        "INSERT INTO conversations"
        " (id, kind, name, project, created_by, created_at, open, description)"
        " VALUES (?, 'group', ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
        " project = excluded.project, created_by = excluded.created_by,"
        " created_at = excluded.created_at, open = excluded.open,"
        " description = excluded.description",
        (
            conversation_id,
            group.name,
            group.project,
            creator,
            now,
            int(group.joinable),
            description,
        ),
    )
    return Conversation(
        conversation_id,
        "group",
        group.name,
        None,
        group.project,
        creator,
        now,
        description=description,
    )


def add_member(conn: sqlite3.Connection, name: str, caller: str, handle: str, now: str) -> bool:
    conversation_id = f"group:{name}"
    require_member(conn, conversation_id, caller)
    require_participants(conn, [handle])
    cursor = conn.execute(
        "INSERT INTO members (conversation_id, handle, role, joined_at)"
        " VALUES (?, ?, 'member', ?) ON CONFLICT (conversation_id, handle) DO NOTHING",
        (conversation_id, handle, now),
    )
    return cursor.rowcount == 1


def join_group(conn: sqlite3.Connection, name: str, caller: str, now: str) -> bool:
    conversation_id = f"group:{name}"
    row = conn.execute("SELECT open FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    if row is None:
        raise _not_found(conversation_id)
    if caller in members(conn, conversation_id):
        return False
    if not row["open"]:
        raise CallboardError(
            f"{conversation_id} is not open; ask a member to run:"
            f" callboard group add {name} {caller}",
            code="group_closed",
        )
    conn.execute(
        "INSERT INTO members (conversation_id, handle, role, joined_at) VALUES (?, ?, 'member', ?)",
        (conversation_id, caller, now),
    )
    return True


def remove_member(conn: sqlite3.Connection, name: str, caller: str, handle: str) -> bool:
    conversation_id = f"group:{name}"
    require_member(conn, conversation_id, caller)
    cursor = conn.execute(
        "DELETE FROM members WHERE conversation_id = ? AND handle = ?",
        (conversation_id, handle),
    )
    if cursor.rowcount == 0:
        raise CallboardError(
            f"'{handle}' is not a member of {conversation_id}", code="not_a_member"
        )
    emptied = not members(conn, conversation_id)
    if emptied:
        _drop(conn, conversation_id)
    return emptied


def _not_found(conversation_id: str) -> CallboardError:
    return CallboardError(f"no conversation {conversation_id}", code="conversation_not_found")


class _Visible(NamedTuple):
    conversation: Conversation
    open: bool
    joined: bool


def _visible_group(
    conn: sqlite3.Connection, conversation_id: str, caller: str, shown: str
) -> _Visible:
    row = conn.execute(
        "SELECT c.*,"
        " EXISTS (SELECT 1 FROM members m WHERE m.conversation_id = c.id AND m.handle = ?)"
        " AS joined FROM conversations c WHERE c.id = ? AND c.kind = 'group'",
        (caller, conversation_id),
    ).fetchone()
    if row is None or not (row["open"] or row["joined"]):
        raise _not_found(shown)
    return _Visible(conversation_of(row), bool(row["open"]), bool(row["joined"]))


def visible_group_name(conn: sqlite3.Connection, name: str, caller: str) -> str:
    current = group_id(conn, name)
    if current == f"group:{name}":
        return name
    try:
        _visible_group(conn, current, caller, current)
    except CallboardError:
        return name
    return current.removeprefix("group:")


def require_group_member(
    conn: sqlite3.Connection, conversation_id: str, caller: str, shown: str | None = None
) -> Conversation:
    ref = shown or conversation_id
    visible = _visible_group(conn, conversation_id, caller, ref)
    if not visible.joined:
        raise CallboardError(f"'{caller}' is not a member of {ref}", code="not_a_member")
    return visible.conversation


def _require_local_group(conn: sqlite3.Connection, conversation_id: str, verb: str) -> None:
    row = conn.execute(
        "SELECT home, shared FROM group_instances WHERE conversation_id = ?"
        " ORDER BY version DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if row is None:
        return
    state = (
        f"is shared with paired machines (home {row['home']})"
        if row["shared"]
        else "was shared with paired machines before"
    )
    raise CallboardError(
        f"{conversation_id} {state}; {verb} works only on groups never shared", code="usage"
    )


REPOINT_CONVERSATION = (
    "UPDATE members SET conversation_id = ? WHERE conversation_id = ?",
    "UPDATE messages SET conversation_id = ? WHERE conversation_id = ?",
    "UPDATE conversation_aliases SET conversation_id = ? WHERE conversation_id = ?",
)


def rename_group(conn: sqlite3.Connection, conversation_id: str, new_name: str, caller: str) -> str:
    new_id = f"group:{new_name}"
    with write(conn):
        current = canonical_id(conn, conversation_id)
        require_group_member(conn, current, caller, conversation_id)
        _require_local_group(conn, current, "group rename")
        if new_id == current:
            return current
        if conversation(conn, new_id) is not None:
            raise _name_taken(new_id)
        if _reserved(conn, new_id) not in (None, current):
            raise _name_reserved(new_name)
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.execute(
            "UPDATE conversations SET id = ?, name = ? WHERE id = ?", (new_id, new_name, current)
        )
        for statement in REPOINT_CONVERSATION:
            conn.execute(statement, (new_id, current))
        conn.execute("DELETE FROM conversation_aliases WHERE alias = ?", (new_id,))
        conn.execute(
            "INSERT INTO conversation_aliases (alias, conversation_id) VALUES (?, ?)",
            (current, new_id),
        )
    return new_id


def set_description(
    conn: sqlite3.Connection, conversation_id: str, caller: str, description: str | None
) -> str:
    text = clean_description(description)
    with write(conn):
        current = canonical_id(conn, conversation_id)
        require_group_member(conn, current, caller, conversation_id)
        _require_local_group(conn, current, "group describe")
        conn.execute("UPDATE conversations SET description = ? WHERE id = ?", (text, current))
    return current


def delete_group(conn: sqlite3.Connection, conversation_id: str) -> int:
    with write(conn):
        current = canonical_id(conn, conversation_id)
        row = conn.execute(
            "SELECT count(m.seq) FROM conversations c"
            " LEFT JOIN messages m ON m.conversation_id = c.id"
            " WHERE c.id = ? AND c.kind = 'group' GROUP BY c.id",
            (current,),
        ).fetchone()
        if row is None:
            raise _not_found(conversation_id)
        _require_local_group(conn, current, "group remove --force")
        _drop(conn, current)
    return int(row[0])


def group_info(conn: sqlite3.Connection, conversation_id: str, caller: str) -> GroupInfo:
    with read_transaction(conn):
        current = canonical_id(conn, conversation_id)
        visible = _visible_group(conn, current, caller, conversation_id)
        count = conn.execute(
            "SELECT count(*) FROM messages WHERE conversation_id = ?", (current,)
        ).fetchone()[0]
        joined = visible.joined
        level = attention_of(conn, current, [caller])[caller] if joined else None
        return GroupInfo(
            visible.conversation,
            visible.open,
            joined,
            tuple(members(conn, current)) if joined else None,
            aliases_of(conn, [current])[current],
            int(count),
            attention_level(visible.conversation.kind, level) if joined else None,
        )


def attention_of(
    conn: sqlite3.Connection, conversation_id: str, handles: Sequence[str]
) -> dict[str, Attention | None]:
    rows = conn.execute(
        "SELECT handle, attention FROM members WHERE conversation_id = ?"
        " AND handle IN (SELECT value FROM json_each(?))",
        (conversation_id, json.dumps(list(handles))),
    )
    stored = {row[0]: row[1] for row in rows}
    return {handle: stored.get(handle) for handle in handles}


def _store_attention(
    conn: sqlite3.Connection, conversation_id: str, handle: str, level: Attention
) -> Conversation:
    current = canonical_id(conn, conversation_id)
    found = require_member(conn, current, handle, conversation_id)
    conn.execute(
        "UPDATE members SET attention = ? WHERE conversation_id = ? AND handle = ?",
        (None if level == DEFAULT_ATTENTION[found.kind] else level, current, handle),
    )
    return found


def set_attention(
    conn: sqlite3.Connection, conversation_id: str, handle: str, level: Attention
) -> Conversation:
    with write(conn):
        return _store_attention(conn, conversation_id, handle, level)


def set_dm_attention(
    conn: sqlite3.Connection, caller: str, partner: str, level: Attention, now: str
) -> Conversation:
    with write(conn):
        require_participants(conn, [partner])
        conversation_id = ensure_dm(conn, caller, partner, now)
        return _store_attention(conn, conversation_id, caller, level)


def attention_settings(
    conn: sqlite3.Connection, handle: str
) -> list[tuple[Conversation, Attention]]:
    rows = conn.execute(
        "SELECT c.*, m.attention AS level FROM members m"
        " JOIN conversations c ON c.id = m.conversation_id"
        " WHERE m.handle = ? AND m.attention IS NOT NULL ORDER BY c.kind, c.id",
        (handle,),
    ).fetchall()
    return [(conversation_of(row), row["level"]) for row in rows]


DROP_CONVERSATION = (
    "DELETE FROM members WHERE conversation_id = ?",
    "DELETE FROM conversation_aliases WHERE conversation_id = ?",
    (
        "DELETE FROM mentions WHERE message_id IN"
        " (SELECT id FROM messages WHERE conversation_id = ?)"
    ),
    (
        "DELETE FROM receipts WHERE message_id IN"
        " (SELECT id FROM messages WHERE conversation_id = ?)"
    ),
    (
        "DELETE FROM attachments WHERE message_id IN"
        " (SELECT id FROM messages WHERE conversation_id = ?)"
    ),
    (
        "DELETE FROM thread_follows WHERE thread_id IN"
        " (SELECT id FROM messages WHERE conversation_id = ?)"
    ),
    "DELETE FROM messages WHERE conversation_id = ?",
    "DELETE FROM conversations WHERE id = ?",
)


def _drop(conn: sqlite3.Connection, conversation_id: str) -> None:
    for statement in DROP_CONVERSATION:
        conn.execute(statement, (conversation_id,))
