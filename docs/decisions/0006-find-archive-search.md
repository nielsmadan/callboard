# 0006 — Finding, archiving and searching conversations

**Status:** accepted

**Recorded:** 2026-12-05

## Context

An agent had to be told a group's exact name to join it, and the only full conversation list was
`admin conversations`, the observer view that shows every conversation with previews regardless of
membership. Finished work stayed in every list, and recovering an earlier decision meant asking
someone or replaying a chat.

## Decision

- **Archive is one shared, reversible property of a conversation** (schema 16, an `archived` flag
  on the conversation row). It hides the conversation from default listings and search and
  changes nothing else: history by reference, inbox, sends, joins and rings work as before, and a
  new message does not restore it. Closing a group to new posts and permanent deletion are
  separate concerns.
- **Only a registered human archives or restores, named with an explicit `--as`.** The handle is
  looked up in the store directly, never through `CALLBOARD_AS` or bellhop, and an agent handle
  is a usage error. This guards against accidents; it is not access control. No membership is
  needed, and the commands write nothing but that one flag.
- **Agents discover through member-scoped views, not the admin view.** `group list` shows open
  groups and the caller's own groups, without previews or rosters; `conversations` lists the
  caller's DMs, groups and mail. An open group is listed but not readable or searchable until
  joined.
- **Search is a literal, casefolded substring over the caller's own conversations**, with no
  full-text index. Screened (flagged) bodies and flagged mail subjects never match or show, and
  are excluded in SQL before the limit; a mail subject matches only on the thread's root message.
  `--in` naming an archived conversation searches it, since naming is a reference; unscoped
  search needs `--include-archived`. Previews are a bounded window around the first match. The
  query, filters and error text never reach `trace.jsonl`.
- Amended 2026-12-07 by [0007](0007-lifecycle-attention-filters.md): the query is optional, and
  search takes the same filters as `history` and reports `more`.
- **The observer feed carries archive state live.** Every admin summary has `archived`; an
  archive-only change is a `messages` event with no messages and an unchanged cursor. The app
  shows Chats and Archive tabs from that feed and stays read-only.

## Consequences

- Search reads every candidate message of the caller's conversations; a store large enough to
  make that slow needs an index (FTS) as a later, additive change.
- A DM is addressed by its canonical id (`dm:<a>:<b>` as listed), not in either participant
  order.
- Bellhop needed no change: listing and search identify the caller as every read command does.
