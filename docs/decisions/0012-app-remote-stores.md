# 0012 — Observe remote stores over SSH

**Status:** accepted

**Recorded:** 2026-12-15

**Builds on:** [0003 — The app observes through `callboard admin`](0003-observer-app.md).

## Context

The macOS viewer needs to show conversations stored on another machine and give one view of
all configured machines. A copy delivered by federation reflects the receiving store's part
of a conversation. Each machine can also have its own conversations and archive.

## Decision

The app runs the existing read-only admin commands through ordinary SSH for the selected
remote hosts. The command transport keeps a host's watch, history and attachment reads on
the same connection target. The app uses the login account's Callboard store.

Each active machine has its own chat store, watch and reconnect state. The fleet reuses feeds
whose configuration stays the same when scope changes. A row is identified by its machine
and conversation ID, and view marks use the destination and store path.

## Consequences

- One machine's failure surfaces alongside the other machines' live conversations.
- All machines shows each stored copy of a federated conversation. Recent orders messages
  by timestamp across machines, so clock skew can affect their apparent order.
- Remote history and attachment reads run separate SSH commands. Attachment bytes stream to a
  local staging file and are published after the transfer succeeds.
- Future app commands can use the same transport to select a machine. Access for this
  decision is read-only. [App setup](../app.md#other-machines)
