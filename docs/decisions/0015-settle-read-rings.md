# 0015 — Reading settles the ring

**Status:** accepted

**Recorded:** 2026-12-24

**Amends:** [0002](0002-bellhop-deadlines.md) (`settle` gets at most 2 seconds, and the ring of a
read message is not sent again).

## Context

Agents were rung for messages they had already read, because a ring waits in Bellhop until the
recipient's session can take it. Callboard owns read receipts, so only it knows which rings are
obsolete.

## Decision

A command that marks messages read passes the recipient's `pending` and `sending` rings for them to
`bellhop settle`, after printing and outside any transaction. A sending command does the same, before
it prints, for a message read while its ring was being handed over. A `sent` ring never waits again,
so asking about it would cost a process and withdraw nothing.

The call is best effort, and a failure changes neither the output nor the exit code. It gets 2
seconds, not the worst case ADR 0002 gives other calls, because cutting it off costs one extra ring
and nothing else. None starts once the command's bellhop budget is spent. A `sending` ring can
return to `pending`; it is not settled again, which costs one extra ring in a rare case.

Bellhop's `read` state covers both a hold taken from its inbox and a settled ring. Only the first
shows that the text arrived. `bellhop_client.arrival` tells them apart by the detail text, and
treats a `read` with a detail it does not know as unproven. A `read` that does not show arrival,
settled or unknown, is not stored on an inline receipt that is unread or whose message is deleted,
where it would pass for delivery.

## Consequences

- A receipt can show `ping_state` `read` for a ring that was never delivered. `read_at` is what
  shows that the recipient has the message.
- A ring with no Bellhop ID is not sent once its message is read, and stays `pending`. That includes
  a send that timed out: Bellhop may already hold it, callboard never learns its ID, and it can
  still arrive.
- With a Bellhop that has no `settle`, each read with a waiting ring costs one refused call. The
  trace records it as unsupported, not as a failure.
