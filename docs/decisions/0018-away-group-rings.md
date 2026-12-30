# 0018 — Opt-in group rings through away

**Status:** accepted

**Recorded:** 2026-12-30

**Amends:** [0008](0008-away.md) and [0017](0017-startup-autojoin.md)

## Context

An agent marked `away` holds every incoming ring so unrelated messages do not wake or disturb it.
Some setups still want one explicit local human bridge to wake or ring one away agent in one
specific local group topic, while keeping every other message (DMs, mail, other groups, other
senders, broadcasts and unmentioned traffic) held. Without support in Callboard, the mention was
always held, and waking a stopped agent whose startup hook runs `callboard autojoin` would also
silently end its away state.

## Decision

Add an opt-in `[away]` table in `config.toml` with `[[away.allow_group_rings]]` entries selecting
an exact `(sender, group, recipient)` triple:

- **Narrow local-only matching, zero schema changes.** Each entry requires exact local names
  (`sender`, `group`, `recipient`) with `sender != recipient` and no duplicates. At insert time
  (`messages.send_group`) and again on pending retry and per-send recheck (`ping._hold_away`,
  `ping._recheck_ring`, `messages.exempt_pending_rings`), a receipt qualifies only when:
  - the conversation is an ordinary local group (never shared or federated) whose current canonical
    `conversations.name` equals `group` (renaming away fails closed immediately);
  - `sender` is an active local `human` member and `recipient` is an active local `agent` member
    with a route whose attention is not `mute`;
  - the message body explicitly `@mentions` `recipient` (unmentioned posts, `@all`/`@here`
    broadcast-only posts and thread-follower replies without an explicit `@recipient` stay held).
- **Idle-only delivery, normal safeguards, truthful away reporting.** An eligible away receipt
  rings at `idle` (never `--now`; `--now` on a non-muted exempt mention is capped to `idle` both on
  initial send and pending retry, while `--now` on a muted group stays held). Existing Bellhop
  `idle` `--wake` behavior handles both stopped configured targets and live recipients without a
  separate liveness lookup. Screening, membership and delivery safeguards are unchanged. Send
  output continues to list away recipients truthfully in `away` rather than inferring delivery from
  eligibility.
- **Fail-closed rechecks without extra I/O on ordinary rings.** When no `[[away.allow_group_rings]]`
  rules are configured (the default), no config reload runs on per-send recheck. When rules are
  configured and a pending `idle`/`now` ring targets an away recipient, `_recheck_ring` reloads
  config outside write transactions before `_refresh_hold`, holding if the rule was removed or
  deferring without ringing if config cannot be parsed.
- **Preserve away on startup `autojoin`.** When a configured `[[away.allow_group_rings]]` recipient
  starts via `callboard autojoin`, both `_handle_existing` and startup rejoin/rebind
  (`_join_new_session` / `store.Session.preserve_away`) keep its away state intact until explicit
  `callboard back` runs.
- **No sender authentication claims.** Local handles and `--as` are labels shared within the local
  OS user account, not proof of identity.

## Consequences

- Default behavior without configuration is unchanged and schema version stays at 23.
- Rollback requires only removing `[away]` from `config.toml` before downgrading to an older
  Callboard binary.
