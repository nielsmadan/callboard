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
  view that prints a body shows the deletion. `messages.deleted_at` marks it for JSON, text views
  and replay, and an observer trigger publishes the change. Text views place `[deleted]` in the
  message header before `:` (and in `search` right after the timestamp, ahead of any mail subject;
  dropping the leading `[deleted]` line in presentation while keeping the stored body unchanged),
  and inbox thread hints mark a deleted root unquoted while thread reply rings omit its subject, so
  sender-authored text cannot imitate a real deletion record.
- **Two authorities.** `callboard delete` resolves the handle from the running session and accepts
  only that handle's own messages. It takes neither `--as` nor `CALLBOARD_AS`. A message that is
  missing and one sent by somebody else give the same error. `callboard admin delete` covers any one
  message and records `local_operator`, without naming a person, because local OS access is all it
  proves. The handle of the session it ran in is kept as an observation when Bellhop can tell.
- **A screened reason, off the command line.** The reason comes from stdin or a prompt, since
  arguments appear in process lists and shell history. It is at most 500 characters. Callboard
  refuses one that repeats 12 characters of the original in a row, or a shorter one on alphanumeric
  boundaries (so an incidental substring inside another word, such as `ok` in `took`, is allowed
  while standalone or punctuated quotations are still refused), and tailors the error message to
  which rule matched. It checks
  before screening and again in the transaction. It then screens the reason alone. Anything but an
  allow, including disabled screening, refuses the deletion. Errors and audit events never repeat
  the reason or the message.
  - Amended 2026-12-25: `--no-reason` deletes without reading stdin or screening, storing the fixed
    text `no reason given` without running the quotation check, so messages can be deleted when
    screening is off as well as when it is on. A written reason still requires screening to be
    enabled.
- **A permanent record.** `message_deletions` has no foreign key to the message and triggers that
  refuse updates and deletes, so it outlives a deleted group.
- **Evidence in classes.** For each recipient, `known` means a recorded read or a confirmed
  ring that carried the full text. `uncertain` means a copy may have been seen: a pointer, an
  unsettled ring, or a peer's store. `none` means no route to the text was recorded. A read of
  the tombstone changes nothing. Two things can raise the class afterwards: a late confirmation of the
  Bellhop message that carried the original, and a read or group report from a paired machine. A
  machine on this version never reports a read of its own tombstone, and an older one cannot have a
  tombstone. A report about a reader not yet listed adds them. The Bellhop lookups ignore the age of the ring and are bounded by
  batch size and count instead; a missing or failed answer proves nothing. The author of a message
  the operator deletes is listed as `author`, which is not evidence of a read.
- **A tombstone read stays local.** `receipts.tombstone_read` marks a first read made after the deletion.
  It clears the inbox and never becomes a read receipt for a peer.
- **Notices outside receipts.** A known local recipient gets one Bellhop message with the ID only.
  Its state lives in `deletion_recipients`, so code that looks for unread receipts to ring cannot
  find it. It is sent `idle`, or `hold` for an away or muted recipient, and never with `--wake`. It
  goes only to the route that held the original; a handle now bound elsewhere is skipped, and a
  read through `--as` or `CALLBOARD_AS` leaves `holder_route` unset (`holder_unknown`) so the
  bound session is not notified for text it did not read. For a group
  message, current membership is checked just before sending: someone no longer in the group is skipped
  as `not_a_member`. If the group itself is gone nobody can be checked, so nobody is notified. Every
  command that can raise the class also sends notices that were never tried, and so does the
  federation worker. A stored notice that waits for a stopped agent is a success, not a warning.
- **One key, and uncertainty written first.** The key is `delete:<id>:<handle>`. A notice is stored
  as `uncertain` before the send, so a crash cannot hide a send. Retries reuse the key until
  seven days after the deletion, inside the time Bellhop keeps finished messages. A notice that was
  never tried does not expire, because it cannot be a duplicate. After that, or when Bellhop reports the
  key belongs to other text, the state stays `uncertain` and nothing more is sent.
  - Amended 2026-12-31: which commands retry an `uncertain` notice is now recorded. `doctor --reping`
    retries those of every deleted message, `receipts <id>` those of that message, and a send those of
    its own message if it was deleted while the send was running. `inbox`, `back`, `federation sync`
    and the federation worker send only notices that were never tried. The behavior is unchanged.
- **Rings are switched off.** Deleting sets an unread receipt's `ping` to `none`, no pending or
  repair path selects a deleted message, read or not, and queued rings in a batch are rechecked
  immediately before submission (rings already in flight remain tracked via late-evidence triggers).
- **Queued copies are canceled by identity.** Every federated send claims its queue row first. A
  delivery never claimed is `message_deleted`; one that was claimed, and every group submission, is
  `message_deleted_unconfirmed` until an acknowledgement arrives. A reply below a canceled
  copy is not sent to that recipient: it keeps its local link and fails with `parent_delivery_failed`,
  as a direct reply to any failed parent already did. A group reply whose ancestor failed for another
  reason is still sent without its link. A queued payload that cannot be identified is left alone
  and counted. The wire format does not change.
- **Deletion and redaction do not cross.** Each refuses a message the other has finished with.

## Consequences

- Nothing is recalled from sessions, transcripts, Bellhop, peers, relays or backups. SQLite free
  pages and the WAL are not erased.
  - Amended 2026-12-25: Callboard enables `PRAGMA secure_delete = ON` during the deletion write;
    after committing the deletion, it runs a best-effort `VACUUM` and non-blocking
    `PRAGMA wal_checkpoint(TRUNCATE)` (also on a repeat of the same deletion). When both succeed,
    no copy of the deleted text remains in the database file or the WAL; when either cannot
    complete (for example when another reader holds the store or disk space is tight), the
    database file or the WAL can still hold old text, and the command warns to run the same command
    again. On a busy store an incomplete clean-up is normal and a repeat settles it. Backups,
    sessions' transcripts, Bellhop, paired machines, relays and a disk's own copies are still not
    reached.
- Screening and the quotation check cannot prove that a reason quotes no part of the message. A short
  secret typed as the reason can pass both, and nothing can then erase it from the permanent record.
- `own message` means the same handle, not the same session, so that a restarted agent can delete its
  own posts. The cost is that a session that takes over a handle can delete what that handle sent. The
  tombstone and the record show which handle did it. Neither command authenticates anyone beyond the OS account.
- Schema 22 is one-way: older executables refuse the store. Receipts from before the upgrade do not
  record which route held them, so their recipients are listed as known and not notified.
- The wire format and protocol version are the same, but group delivery reports can carry the new error
  names. An older author's machine accepts them. If a copy it was told is
  `message_deleted_unconfirmed` turns out to have arrived, it acknowledges and discards the receipt and any read, so they are not
  sent again after an upgrade. The delivery stays failed, and a later deletion or redaction there
  works from that. Paired machines should be upgraded before group messages are deleted.
- Direct messages queued at the upgrade count as possibly sent, in `admin redact` too, because the old
  store did not record attempts.
