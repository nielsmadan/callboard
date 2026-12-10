# 0010 — Group broadcasts

**Status:** accepted

**Recorded:** 2026-12-10

**Amends:** [0007](0007-lifecycle-attention-filters.md) (who a group message mentions: `@all`
and `@here` add members to the mentioned set, so `--now`, `--mentions` filters, attention and
away notices apply to them as to any mention).

## Context

Reaching every agent working on one project, or only the ones running right now, meant naming
each handle. A notification channel separate from groups was considered and rejected: a group
already has membership, attention, history and federation, and a broadcast is a way of choosing
who a group message mentions.

## Decision

- **Two reserved words.** A bare `@all` in a group message mentions every other active member.
  A bare `@here` mentions every other active agent whose route is running. Explicit `@handle`
  mentions are kept first, the sender is never mentioned, and with both words `@all` wins.
  `mentions.broadcast` decides which applies; it matches only the exact words and ignores text
  in one- or two-backtick spans on a line and in ``` or ~~~ fenced blocks (an unclosed fence
  runs to the end), so a quoted `@all` broadcasts nothing. The pattern stays linear on hostile
  bodies. Explicit `@handle` mentions keep their old parsing, code spans included.
  `@machine/all` still names a participant. Direct messages and mail are unaffected.
- **Running means bellhop says so, asked once before the write.** For `@here`, the CLI asks
  `bellhop sessions --json --no-probe` and `bellhop agents` (`identity.running_routes`) before
  the screening pause starts, so the lookup counts against the command's bellhop deadline
  ([0002](0002-bellhop-deadlines.md)) and never runs inside a write transaction. A member counts
  when its route is a running session id, the agent name of a running session, or an agent name
  bound to one; `bellhop agents` is skipped when no session runs. `store.running_agents`
  matches the routes; humans and agents without a route never count. If the lookup
  fails, the message is still sent, `@here` mentions no one on this machine and the sender sees
  a warning; if only the agent list fails, sessions still count and the warning says so.
- **The machine that publishes resolves.** A local group, and a shared group at its home,
  resolve at send time. A post to a group homed elsewhere is queued without a lookup; the home
  resolves it when the post arrives.
- **Across machines, `@here` counts what the home cannot see.** Every agent on another machine
  counts as running. A post that arrives from another machine counts every routed agent at the
  home as running too: the receive path runs under a forced SSH command with a minimal environment and
  a tight deadline, so the home does not ask bellhop there. Those rings follow the peer's
  `allow_wake` and `allow_interrupt`, which are off by default, so they do not start a stopped
  agent unless the user allowed it.
- **`all` and `here` are reserved for new handles.** `join` refuses them as `usage` (exit 2);
  a participant that already holds one can still join again. A bare `@all` or `@here` both
  broadcasts and mentions such a participant by name, even a human, so it cannot be addressed
  alone; from another machine `@laptop/all` names it without broadcasting.
- **No schema or wire change.** The mentioned set is stored as ordinary `mentions` rows and
  ordinary ring levels.

## Consequences

- `@here` is a snapshot. A ring that is retried later, by `doctor --reping`, can start an agent
  whose session stopped after the message was sent; marking such receipts never-wake would need
  a schema change.
- `@all` in a large local group rings every agent member; rings that do not finish inside the
  deadline stay pending for `doctor --reping`, as with many explicit mentions.
- A broadcast is a mention for every reached member, so it shows in `--mentions` filters and
  inbox mention counts, and `--now` interrupts each one.
