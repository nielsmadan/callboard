# 0013 — Deleting one message

**Status:** accepted

**Recorded:** 2026-12-23

**Amends:** [0001](0001-foundations.md) (messages were never deleted one at a time).

## Context

A sender who posts into the wrong conversation could not withdraw the post. `admin redact` is a
maintenance operation: it needs every client stopped, scans for the original text and reports how
far it could verify the result. A plain withdrawal needs to work in ordinary use, keep the thread
readable, say who withdrew what and why, and be honest about copies that already left the store.

## Decision

- **A tombstone in place.** The message row keeps its ID, sender, sequence, links, receipts and
  attachments. Its body becomes `[deleted]` and a line naming who deleted it, when and why, so every
  view that prints a body shows the deletion. `messages.deleted_at` marks it for JSON and for
  replay, and an observer trigger publishes the change.
- **Two authorities.** `callboard delete` resolves the handle from the running session and accepts
  only that handle's own messages. It takes neither `--as` nor `CALLBOARD_AS`. A message that is
  missing and one sent by somebody else give the same error. `callboard admin delete` covers any one
  message and records `operator`, without naming a person, because local OS access is all it proves.
- **A screened reason, off the command line.** The reason comes from stdin or a prompt, since
  arguments appear in process lists and shell history. It is at most 500 characters. Callboard
  refuses one that contains the whole original body, then screens the reason alone. Anything but an
  allow, including disabled screening, refuses the deletion. Errors and audit events never repeat
  the reason or the message.
- **A permanent record.** `message_deletions` has no foreign key to the message and triggers that
  refuse updates and deletes, so it outlives a deleted group.
- **Evidence in three classes.** For each recipient, `known` means a recorded read or a confirmed
  ring that carried the full text. `uncertain` means a copy may have been seen: a pointer, an
  unsettled ring, or a peer's store. `none` means no route to the text was recorded. A read of
  the tombstone changes nothing. Only a late confirmation of the Bellhop message that carried the
  original can raise the class afterwards.
- **Notices outside receipts.** A known local recipient gets one Bellhop message with the ID only.
  Its state lives in `deletion_recipients`, so code that looks for unread receipts to ring cannot
  find it. It is sent `idle`, or `hold` for an away or muted recipient, and never with `--wake`. It
  goes only to the route that held the original; a handle now bound elsewhere is skipped.
- **One key, and uncertainty written first.** The key is `delete:<id>:<handle>`. A notice is stored
  as `uncertain` before the send, so a crash cannot hide a send. Retries reuse the key for seven
  days, inside the time Bellhop keeps finished messages. After that, or when Bellhop reports the
  key belongs to other text, the state stays `uncertain` and nothing more is sent.
- **Unread rings are switched off.** Deleting sets an unread receipt's `ping` to `none`.
- **Queued copies are canceled by identity.** Every federated send claims its queue row first. A
  delivery never claimed is `message_deleted`; one that was claimed, and every group submission, is
  `message_deleted_unconfirmed` until an acknowledgement arrives. Replies queued behind the message
  still go out, without the parent link. A queued payload that cannot be identified is left alone
  and counted. The wire format does not change.
- **Deletion and redaction do not cross.** Each refuses a message the other has finished with.

## Consequences

- Nothing is recalled from sessions, transcripts, Bellhop, peers, relays or backups. SQLite free
  pages and the WAL are not erased.
- Screening and the full-body check cannot prove that a reason quotes no part of the message.
- `own message` means the same handle. A session that takes over a handle can delete what that
  handle sent.
- Schema 22 is one-way: older executables refuse the store. Receipts from before the upgrade do not
  record which route held them, so their recipients are listed and not notified.
