# 0014 — Listing direct messages that never arrived

**Status:** accepted

**Recorded:** 2026-12-24

## Context

A ring can be handed to a session seconds before that session ends. The message stays unread and
nothing wakes the recipient. A scheduler can start stopped agents, but it does not know which
messages were lost. Callboard holds the messages, receipts and away facts.

## Decision

Callboard lists, the scheduler decides whom to start, and Bellhop starts. The listing is a read-only
command, `admin recovery-candidates`; it rings, sends and starts nobody.

A listed message starts an agent, so it is listed only on evidence. A wrong entry costs a needless
start, while an omission costs a delay that the message already has. What cannot be shown either way
is reported as skipped.

An unread pointer ring is evidence enough: the agent has not read the text. For a ring that carried
the text, Bellhop's `sent` counts as not arrived. It is the state such a ring keeps when its session
ends first, so leaving it out would miss the case the command exists for.

Muted conversations are left out even for `--now`, which would ring them. A peer without
`allow_wake` cannot start an agent here, so its messages are left out too.

The command never stores what Bellhop answers. `--limit` therefore bounds candidates rather than
receipts, so rings Bellhop has confirmed since cannot fill a page ahead of a lost message.

## Consequences

- A delivery Bellhop cannot confirm can start an agent once for a message it had seen.
- Rings confirmed only in Bellhop are looked up again on each run until they are 24 hours old.
- When Bellhop does not answer, unread pointer rings among the rows examined are still listed. The
  others are reported as skipped, or left for the next page when the run had already settled rows.
- A message older than 24 hours is never listed.
