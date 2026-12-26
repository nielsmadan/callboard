# 0016 — Renaming and describing shared groups

**Status:** accepted

**Recorded:** 2026-12-26

**Amends:** [0005](0005-federation.md) (group metadata replication) and
[0007](0007-lifecycle-attention-filters.md) (rename and describe on shared groups).

## Context

Shared and previously-shared groups could not be renamed or described, and `group create
--description` was refused on shared groups because federation carried only the initial
`GroupKey` name and no descriptions or aliases. Changing a group's name or description meant
leaving it and creating a new one, losing threads, receipts and history.

## Decision

- **Immutable `GroupKey` identity.** `GroupKey(home, name, id, version)` stays immutable in every
  wire exchange. Renaming repoints `conversations.(id, name)` and
  `group_instances.conversation_id` inside one transaction via `conversations.repoint_group`,
  keeping the former name in `conversation_aliases` and leaving message IDs, threads, receipts,
  attention and archive state untouched. All lookup paths resolve through
  `conversations.canonical_id` (and `group_store.group_by_id` where the instance ID is known).
- **Two additive wire operations.** Federation adds `group_edit` (replica to home) and
  `group_metadata` (home to replica) without raising `PROTOCOL_VERSION` (stays 1) and without
  adding fields to existing wire requests.
- **Schema v23 adds `metadata_revision`.** `group_instances.metadata_revision` (`INTEGER NOT
  NULL DEFAULT 0 CHECK (metadata_revision >= 0)`) orders metadata snapshots. Stale or equal
  revisions and updates for retired instances are ignored.
- **Outbox replacement, ordering and cancellation.** `federation_store.enqueue_metadata` replaces
  any queued `group_metadata` row for the same `(peer, group.id)` so only the newest metadata waits
  per peer and group, and removing a peer's last active member cancels queued `group_metadata` for
  that peer and group. `next_work` holds `group_metadata` behind active `group_membership` grants
  whose `deferrals <= q.deferrals` (so a deferred grant for one member does not starve metadata for
  already-admitted members on the same peer) and preserves FIFO order per `(peer, group.id)` for
  `group_edit`, backed by partial indexes `federation_pending_metadata` and
  `federation_pending_edit`.
- **Content-based send on join and share.** When admitting a peer member or repairing missing
  admission, the home sends `group_metadata` when `metadata_revision > 0`, when the stored
  description is non-empty, or when `conversation_id` differs from the original
  `group.key.reference(group.key.home)` (bumping `metadata_revision` from 0 to 1 first when
  content exists). The migration itself sends nothing.
- **Home edits.** `group_edit` deduplicates via `group_changes` (`prior_change`), checks active
  membership and admission revision, rejects non-members or stale admissions with `not_a_member`,
  and rejects taken or reserved names with `group_exists`. No-op edits bump no revision and send
  nothing once `metadata_revision >= 1`; at `metadata_revision == 0` on a shared group that already
  has content (such as one described locally and shared before schema v23), an unchanged edit
  bumps `metadata_revision` to 1 and queues the current metadata for active peers. Concurrent
  renames settle in the order they reach the home.
- **Deferral for older peers and unavailable screening.** `_can_defer` defers
  `("rejected", "unsupported_operation")` and `("temporary", "screening_unavailable")` for both
  `group_edit` and `group_metadata`, `drain_peer` skips a deferred operation for the rest of the
  drain, and the worker cools down those operations per peer independently of normal traffic
  backoff so non-upgraded peers or a broken receiver scorer neither drop metadata edits nor hold up
  posts, reads or membership changes. Sync output and worker logs still report
  `screening_unavailable`.
- **Content-free rejection reporting.** Permanently refused `group_edit` requests appear in
  `DrainResult.edit_rejections`, `outbox.edit_rejections` in `federation sync --json`, and
  worker diagnostics; permanently refused `group_metadata` updates (such as replica
  `group_conflict`) appear in `DrainResult.metadata_rejections`, `outbox.metadata_rejections`,
  and worker diagnostics. Neither ever includes description text.
- **Receiver screening of descriptions.** Both `flag` and `reject` refuse a description. On a
  home `GroupEdit(action="describe")`, a refused description writes a `screening_audit` `reject`
  row, stores nothing, and replies `screening_rejected`. On a replica `GroupMetadata`, a refused
  description records `reject` in `screening_audit`, leaves the description unstored, still
  applies the rename and advances `metadata_revision`, and acknowledges OK so a description
  refusal never holds back a rename. `screening_input_too_large` records an audit `error` and
  stores nothing, replying `rejected` with code `screening_input_too_large` at the home and
  behaving like a refused description on replicas (leaving the description unstored, applying the
  rename and `metadata_revision`, and acknowledging OK). `screening_unavailable` records an audit
  `error` and returns `temporary` without applying. Descriptions never enter rings or `trace.jsonl`.
- **Replica name collisions.** If a `GroupMetadata` target `group:{home}/{name}` is already
  taken or reserved by another conversation on the replica, it refuses with `group_conflict`,
  changes nothing, and leaves posts working.
- **Scope.** `group create --description` works on shared groups. `group remove --force` remains
  restricted to groups that were never shared.

## Consequences

- Schema v23 locks out older binaries (`schema_too_new`). Upgrade all callboards sharing a store
  together.
- A peer receiving the group for the first time after renames receives the current name,
  description and original name from `GroupKey` as a former name, not intermediate names.
- A deferred `group_edit` whose author left before the home upgraded ends as a visible
  `not_a_member` refusal.
- Bellhop and the macOS app needed no change.
