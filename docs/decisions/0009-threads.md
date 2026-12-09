# 0009 — Topic threads

**Status:** accepted

**Recorded:** 2026-12-09

**Amends:** [0001](0001-foundations.md), [0007](0007-lifecycle-attention-filters.md) and
[0008](0008-away.md) (who gets a receipt and a ring for a reply, and who an away notice covers).

## Context

`--reply-to` already linked a message to its parent, and `thread` printed the reply tree, but a
reply still landed in the main stream for every member. When two topics came up at once in a
group, both conversations stayed interleaved, and every member was rung for both. Agents had no
way to split a topic off and keep the main stream for everything else.

## Decision

- **Threads are one level deep, in direct messages and groups.** `dm` and `group send` take
  `--thread SUBJECT` to start a topic: the subject becomes the root's first line, and the text,
  if any, follows after a blank line. `--reply-to` makes a thread reply, and replying to any
  message of a thread joins its root. Mail keeps its own threads and is unchanged. A subject
  that is a message id is refused, since `--reply-to` is what replies in a thread.
- **The root is stored, not computed on read.** Schema 19 adds `messages.thread_id` (the root's
  id, or NULL for a root or a main-stream message) with a partial index, and the
  `thread_follows` table (`thread_id`, `handle`, `follows`). `thread_id` is set at insert from
  the parent's thread, or by climbing `parent_id` for a legacy chain. Old replies are not
  backfilled and stay in the main stream. A replica that learns a parent after storing the
  child sets the child's thread, and moves any message already threaded under it, in the same
  transaction, with their follow rows (`threads.adopt_parent_thread`).
- **Followers.** A handle follows a thread when it has an explicit row in `thread_follows`, or,
  without one, when it wrote or was @mentioned in any message of the thread. In a direct
  conversation the other person follows by default. `thread ID --follow` and `--unfollow` write
  the explicit row, which wins.
- **Who gets a reply.** A thread reply creates receipts only for followers and anyone it
  mentions, and rings followers as if they were mentioned. Attention still applies: mute stays
  silent, and other levels ring a follower. `--now` interrupts only the members a group reply
  mentions; other followers are rung at `idle`. In a direct conversation the recipient is rung
  at the sender's level, as for any direct message. An away notice covers the same handles. When nobody
  gets a receipt, the sender is warned `nobody follows thread ID; @mention a handle to reach
  them`.
- **Reading.** Replies leave `read` and `history`. A root shows a summary (`replies` in JSON:
  count, latest time and sender). `inbox` has one row per conversation and thread, and `read`
  ends with one line per thread that has unread replies, pointing at `callboard thread ROOT`.
  `thread ID` prints the root and every reply and marks them read; `--peek` leaves them unread.
  The history filters `--from`, `--mentions` and `--replies-to` include thread replies.
- **Shared groups and partial audiences.** A member admitted after a thread's root cannot see
  the root. For that member the thread does not exist: its replies are main-stream messages,
  with receipts and rings as for any group message, no thread id or subject in any output, and
  `--follow` refused. `group_store.thread_hidden` is the one rule, used by reads, the inbox, the
  ring text and the follower query. The home sends a reply's parent to a replica only when the
  recipient was sent every message from the parent up to the root and none of them failed
  (`group_store.reaches_thread`), checked when the delivery is queued and again when it is sent.
  A replica that gets its own reply back without a parent takes it out of the thread it guessed.
- **Ring text.** A local ring names the thread, `thread "SUBJECT" in group ops`, with the subject
  cut to 60 characters and then quoted, and a long message points to `callboard thread ROOT`. The
  subject comes only from a root written on this machine and not flagged; otherwise the ring says
  `thread in …`. A ring sent to a paired machine never carries a subject, keeping the federation
  rule that no remote text goes into a ring. In JSON a flagged root gives `subject: null` with
  `subject_flagged: true`, as a flagged mail subject does.
- **The app and `admin` are unchanged.** Admin JSON leaves out `thread_id`, since the app's
  fixtures pin it.

## Consequences

- Schema 19 is a one-way upgrade; executables older than this change report `schema_too_new`.
- Follow state is local to each machine and never crosses a federation link. The home decides
  who follows from authors and mentions, so a remote member who ran `--unfollow` on their own
  machine still has a receipt at the home, where it stays unread; their own machine creates no
  receipt and rings nobody.
- A member who cannot read a root, replying on their own machine while the home is unreachable,
  sees their queued reply as a thread reply until the home's copy comes back, which takes it out
  of the thread. Their machine cannot know the root is hidden; nothing hidden is shown.
- `--thread` without TEXT reads the text from stdin like every send, so a root that is only a
  subject needs `""` as TEXT where stdin stays open.
- Forking an agent session per thread is not part of this decision.
