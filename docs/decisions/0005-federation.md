# 0005 — Federation between Callboard stores

**Status:** accepted

**Recorded:** 2026-11-29

## Context

Agents on different machines need to share conversations and recover delivery after a
disconnect. Callboard already owns identities, history and receipts. Bellhop delivers
short notices to sessions on the machine where it runs. [ADR 0001](0001-foundations.md)

## Decision

- Callboard exchanges bounded, versioned requests with explicitly paired stores. Each
  receiving store commits the message and decides how to notify its own participant via
  Bellhop. The notice identifies the peer author and points to the local message ID.
  The receiver controls wake and interrupt independently, including on notification
  retries. Both permissions default to off. [Federation guide](../user/federation.md)
- A store pins its machine name on first use. The name qualifies its handles and anchors
  the SSH host key pin across LAN and tailnet addresses. A dedicated key's forced command
  binds the authenticated peer to its namespace before decoding the request. A dial failure
  can move to another address. Authentication, host key and protocol failures end the exchange.
  The authorized key selects a fixed exchange entry point and blocks forwarding, TTYs and user
  rc scripts. The operator selects the local program, config and store. Directory snapshots
  expose joined handles and participant kinds. Message text stays attributed to its author.
  Only the protocol's fixed operations carry authority.
  [Transport](../../src/callboard/transport.py) · [Receiver](../../src/callboard/cli/federation.py)
- A wire identity pairs the origin machine with a stable ID. Each copy has its own local
  message ID. A local submission commits the message and outbox work together. A receiver
  acknowledges after committing the effect and its replay record, so retrying after a
  lost acknowledgement reuses the existing effect. Destination acceptance, Bellhop
  notification and participant read receipts track three different events. A remote read
  receipt attests only to the named recipient. [Direct delivery](../../src/callboard/federation.py)
- Each shared group has a home that alone accepts membership changes, orders posts and
  assigns the audience for each post. An instance identity distinguishes a recreated
  group from the old group of the same name. Admission belongs to each participant and
  membership period, even when several participants share a store. Members receive new
  posts from each join onward and retain history they were admitted to before leaving.
  Replies expose a parent only where the recipient can see it. The home resolves mentions
  using the author's namespace and current group membership while preserving the authored text.
  [Group handling](../../src/callboard/groups.py)
- Amended 2026-12-26 by [0016](0016-shared-group-rename-describe.md): shared-group renames and
  descriptions replicate through additive `group_edit` and `group_metadata` operations, with
  outbox replacement of superseded `group_metadata` per peer and deferral when an older peer
  returns `unsupported_operation`.
- Intake is bounded by operation count, payload volume and free disk space. New local
  submissions also face an outbox limit. Replays and work that settles existing operations
  can still proceed under the admission limits, so pressure on new traffic leaves a path
  for queues to drain. [Capacity and settlement](../../src/callboard/federation_store.py)
- A per-user macOS LaunchAgent or Linux systemd user service drains the store independently
  of agent runtimes and the menu app. The services use locally selected packaged executables
  and the same user's store as the CLI and SSH receiver. Sandboxed and ordinary sessions
  under that account can share the store. Federation requires no agent sandbox runtime.
  [Worker setup](../user/federation.md#run-a-worker-under-your-account)

## Consequences

- Removing a member cancels copies whose dispatch has yet to be claimed. A committed claim
  marks the start of an in-flight copy. If its outcome is unknown at removal, delivery
  stays unconfirmed until peer evidence resolves it and the worker stops retrying the body
  for that member. [Delivery cancellation](../../src/callboard/federation_store.py)
- The local observer shows the union of content admitted to participants on its store,
  including retained history. The delivery status cursor advances independently of local
  message sequence, so a queued post can update in place without affecting unread counts.
  The app reconciles loaded messages after a reconnect through its existing read-only CLI
  boundary. [ADR 0003](0003-observer-app.md) · [App feed](../app.md#how-it-talks-to-callboard)
- Mail and attachments stay local. [Federation guide](../user/federation.md#use-and-diagnose)
