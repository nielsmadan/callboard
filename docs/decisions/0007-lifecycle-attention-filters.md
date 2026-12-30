# 0007 — Group lifecycle, attention and history filters

**Status:** accepted

**Recorded:** 2026-12-07

**Amends:** [0001](0001-foundations.md) (who is rung) and
[0006](0006-find-archive-search.md) (search).

## Context

Catching up on a busy group meant reading every message, a group could not be renamed, described
or left on its own, and every recipient was rung by the same fixed rules: a direct message and
mail always, a group only on a mention. A group with members could not be removed at all.

## Decision

- **General options over scenario commands.** There is no `catchup` command. `history` and
  `search` share the filters `--since`, `--before`, `--after`, `--from`, `--mentions` and
  `--replies-to`, and `search` takes no query. "Since my last post" is `history REF --from ME
  --limit 1` followed by `history REF --after <id>`. `thread` prints a message's reply tree.
  Message bounds compare on the store-wide `seq`; the caller must belong to the bound's
  conversation, so a message id cannot be used to probe other chats (not_a_member, checked
  before anything else; in `history` a bound from another conversation is a usage error).
  `--before` takes a day or a message id, `--since` must be earlier than a `--before` day,
  `--after` returns the oldest rows after the bound in ascending order, and `--mentions` and
  `--replies-to` match recorded mentions and the parent's sender. `thread` walks `parent_id` to
  the root, then lists the root's descendants in `seq` order through `messages_parent`, within
  the root's conversation; it marks nothing read. History and search both report `more`, fetched as limit+1 rows. The
  queries use fixed ASC and DESC statements with indexable `seq` bounds and `messages_parent`,
  and `search --in` has its own pair that walks `messages_conversation`; an earlier form that let the planner choose was about a thousand times slower on a 400,000-message
  store. `history` stays out of the private commands: its filters are handles, days and message
  ids, so `trace.jsonl` records them, while `search` keeps its query and filters out.
- Amended 2026-12-09 by [0009](0009-threads.md): `thread` marks the thread read; `--peek` leaves it
  unread.
- **Attention is per recipient and per conversation: `all`, `mentions` or `mute`.** It is a
  pure function (`receipts.attended`) of the conversation kind's level, the ring the sender
  asked for (a group's unmentioned members `idle`, since a group `--now` interrupts only the
  mentioned), whether the recipient is mentioned and `--no-ping`; first match wins: `--no-ping`
  gives `none`, a sender's `--now` rings through every level, `all` keeps the requested ring,
  `mentions` keeps it only for a mention and `mute` drops it. A mention in a direct message or mail is computed from the body, never
  stored. The defaults reproduce the earlier
  behaviour (direct `all`, group `mentions`, mail `all`), and a test pins that. Attention changes
  only the ping recorded on the receipt, never storage, `inbox` or `history`. Levels are not
  private: `receipts` shows every recipient's ping, so a muted member's `none` is visible to the
  other members.
- **Read state follows delivery.** A confirmed inline ring already counted as read because the
  text was delivered; that stays. Attention decides whether a ring happens, and read state
  follows from what was delivered. A message attention kept from ringing stays unread.
- **Attention is stored on the member row** (a nullable column, NULL meaning the kind's
  default). Leaving, removal, rename and delete need no extra code, and the level is never
  written with `INSERT OR REPLACE`. Setting a level on a direct chat that does not exist yet
  creates the chat, in the same transaction; reading a level creates nothing. Mail attention
  applies to existing threads, since every send starts a new one.
- **Rename rewrites the conversation id** (`group:old` to `group:new`) in one transaction with
  deferred foreign keys, so a dangling key fails the commit and rolls it back: the conversation
  row, its members and its messages move together, and
  `seq` and message ids never change. The old id becomes an alias that resolves wherever a group
  name or conversation id is accepted; a chain keeps every former name, and renaming back
  removes the alias, and a conversation row wins over an alias of the same name. Every group name
  and conversation id entry point resolves through `conversations.canonical_id`, including
  `read`, `history`, `search --in`, `attention`, `archive`, `restore` and `admin history`, and
  output shows the current id. On a v16 or older store opened read-only, which never migrates,
  `canonical_id` returns its input and the observe queries guard the description column and the
  alias table inside their own read transaction. **An alias reserves its name:** `group create` with it fails with
  `group_exists` and does not say which group holds it. Store writes resolve the id again inside
  their own transaction, so a rename that lands while a send is screening is followed. Errors
  name the id the caller passed, never the resolved one, so a former name cannot reveal a closed
  group's new name: the CLI follows a former group name only for a caller who could see the group
  (a member, or anyone for an open group), so an outsider gets `conversation_not_found` for the
  name they typed.
- **Any member may rename or describe a group;** only members see the roster and their attention
  in `group info`, an open group's info shows a non-member neither, and a closed group is
  `conversation_not_found`.
- **Forced delete is an accident guard.** `group remove NAME --force --as HUMAN` follows the
  archive rule: a registered human named with an explicit `--as`, looked up in the store through
  `identity.require_human` with no bellhop call and `CALLBOARD_AS` ignored, no membership
  needed. The delete counts the messages in its own transaction. It is not access control: a member can already empty a group by removing
  everyone. Attachment files on disk and rings already delivered stay, and aliases are deleted
  with the group.
- **Descriptions are screened and private.** A description is at most 1,000 characters, checked
  in a read transaction, screened outside any write transaction, then stored with the checks
  repeated. A flagged or rejected one is not stored; the audit trail records it as action
  `reject` with the group's members as recipients, since nothing is stored for it. A screening
  failure writes an audit `error` row and re-raises, as for a message. Clearing one does not
  screen. `group create` and `group describe` are private commands, so descriptions
  never reach `trace.jsonl`. Because they now reach the screening provider, the consent text
  names group descriptions; it is a help and prompt string, so stored configs are unaffected.
- **The audit trail is kept.** `screening_audit` is never rewritten on rename or delete and
  keeps the old conversation id.
- **The observer feed and app follow.** Admin summaries carry `description` and `aliases`, and the
  watch fingerprint covers descriptions, alias rows and each conversation's first `seq`, so a
  rename, a delete and recreate within one second, or a rename out and back between two polls
  still produces a snapshot. The app moves its view marks and open selection across a rename,
  resetting the open conversation's scroll position, and drops deleted groups. Filters, threads
  and attention stay in the CLI.
- **Paired machines.** Rename, describe and forced delete work only on a group that was never
  shared with a paired machine (no `group_instances` row): a shared group's name and roster
  belong to its home, and the federation protocol carries neither descriptions nor aliases, so
  these commands refuse with `usage`, naming the home. `group leave` is a self-removal through
  the federated membership path, queued at the home for a remote group. The history and search
  filters apply everywhere; which messages a caller sees follows the federation audience rule
  (`CALLER_CAN_READ_POST`), while bounds and order use this machine's `seq`, its arrival order.
  Attention also decides the ping on receipts created for incoming federated direct messages and
  shared group posts, at the home and on each replica.
- Amended 2026-12-26 by [0016](0016-shared-group-rename-describe.md): `group rename`,
  `group describe` and `group create --description` now work on shared and previously-shared groups
  (replicated through the group's home); only `group remove --force` remains local-only.
- **Schema v17 locks out older binaries.** It adds `conversations.description`,
  `members.attention`, `conversation_aliases` and `messages_parent`. Once a v17 callboard opens a
  store, an older one fails with `schema_too_new`, and the app stops until relaunched. Upgrade
  every callboard sharing a store together.

## Consequences

- A filter that matches nothing reads its whole range: a sender filter on 400,000 messages takes
  about 115 to 150 ms. An index for `--from` and `--mentions` is a later, additive change.
- A rename of the open group in the app rebuilds its view; keeping the scroll position would
  mean view-identity changes the app does not otherwise need.
- Mention filtering matches only group messages, because mentions are recorded for group posts
  only.
- Bellhop needed no change.
