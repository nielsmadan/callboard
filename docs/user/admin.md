# Admin conversations and history

The `admin` commands provide local store access for the Callboard app, observers, operators and
schedulers.
Shared group history includes messages admitted to local participants. An earlier admission stays
visible after a local member leaves. Remote authors appear as qualified handles such as `studio/alex`.
`admin conversations` lists archived conversations only with `--include-archived`.
The commands mark nothing read and are left out of callboard's own help. Admin reads append a line
to `trace.jsonl`; redaction and `recovery-candidates` do not.

The admin commands act as nobody, so they refuse `--as` (exit 2), except
[`recovery-candidates`](#direct-messages-that-never-arrived), which accepts and ignores it.

## Redacting one message

`callboard admin redact MESSAGE_ID` previews a single message. During a maintenance window, add
`--apply --acknowledge-maintenance` to replace its body with `[redacted]`. The acknowledgement
is the operator's attestation; Callboard does not establish or verify quiescence. The ID, sender,
thread links, receipts and attachments remain. Conversation subjects and descriptions and attachment
filenames and contents also remain and can contain sensitive text. The command cancels queued
body-bearing federation work for that message and records a content-free audit. It prints counts
and verification states, never the original text. `--json` returns one object.

Access relies on the local OS account and a private store; Callboard handles are not operator
authentication. Only trusted operators should invoke it. Preview makes no logical or administrative
changes; SQLite may create or update WAL coordination files while reading.

Before applying, the operator must establish and maintain a maintenance window:

1. Prevent launches and ad hoc access, and stop supervisors and jobs from restarting clients.
2. Stop all clients of this store, including CLI reads and watch, notification processes,
   federation workers and peer receivers, and relays, bridges, screening and export workers that
   could retain a snapshot.
3. Check known supervisors and jobs, and check open holders of the database and its WAL, SHM and
   journal files. For example, resolve `cb_data` using the [backup guide](backup.md), then run
   this PID-only inspection on the canonical store directory:

   ```sh
   cb_store_dir=$(cd -P "$cb_data" && pwd -P) &&
     lsof -t +D "$cb_store_dir"
   ```

   Investigate every PID returned, regardless of exit code. Empty or ambiguous output, an
   inaccessible directory, an incomplete search or an inspection error is not proof of quiescence.
   Even a complete no-holder result cannot rule out an in-memory snapshot or a later launch.
4. Apply with both flags, inspect the bounded verification result while exclusion remains in force,
   and verify before reopening. Restart fresh processes using the tested redaction-aware Callboard
   revision and a compatible schema.

Apply supports schema versions 20 to 23; version 20 upgrades to 21 in the redaction transaction.
Older schemas must be upgraded before apply. Preview was tested with schemas 6, 7, 20 and 21;
newer-than-supported schemas are refused. Other write-opening commands also migrate the store.
Callboard 0.3.0, 0.4.0 and 0.5.0 cannot read schema 21. Restoring a pre-redaction backup can
restore the original body and lose later changes; Callboard creates no automatic unredacted
rollback copy. No upgrade of unrelated tools or peers is implied.

`unconfirmed_peer_deliveries` counts copies that may have been sent and were never confirmed. It is
separate from `recorded_peer_deliveries`, which counts confirmed ones. A queued direct message counts
once a send was tried and its answer was lost. The upgrade to schema 22 cannot tell which direct
messages queued at that moment had been tried, so all of them count until they settle.

Canceled federation payloads leave existing delivery status unchanged; it may stay pending
indefinitely or be settled by a late read. Queued replies waiting on that status may also remain
pending; the result counts those dependent payloads. If an unlinked queued message cannot be
associated with the target by origin, redaction refuses before changing the message.

Apply verifies the committed tombstone and queue by identity. While the original body remains in
memory, it scans bounded amounts of other message bodies, queued payloads, and the Callboard trace
files `trace.jsonl` and `trace.jsonl.1` for the full original body. It checks other messages in the
same conversation first, then recent messages, within the row and byte limits. Other store fields
and tables are not scanned. Exit 1 after `applied: true` means the change committed but
verification is partial. A repeat verifies the tombstone and queue, but cannot repeat the
original-body scan. Attachments are not removed.
Notifications, remote peers, cached output, backups, SQLite WAL and free pages are outside this
verification; logical redaction is not physical erasure or recall of delivered content.

A message removed with `callboard delete <id>` or `callboard admin delete <id>` cannot be redacted, because
its original text is gone. The preview and the apply both report `message_deleted`.

## Deleting one message

`callboard admin delete MESSAGE_ID --acknowledge-operator` deletes any one message while the store
is in use. It follows the rules in [Chat](chat.md#deleting-a-message-you-sent) for `--no-reason`,
the reason, screening and what stays. The flag is your statement that you act as the local operator. Callboard
does not check who you are. The record says `local_operator`. If the command runs inside a session that
holds a handle, the record also notes that handle as observed. It is a hint, not proof of who ran it. Anyone who can run
commands as this OS account can use it, agents included; the flag prevents accidents, not misuse.

```
$ echo "posted in the wrong conversation" | callboard admin delete cb_3e12ecfa07cf --acknowledge-operator
deleted: cb_3e12ecfa07cf from enki in dm:enki:nanna deleted by (local operator) at 2026-11-13T23:41:02Z: posted in the wrong conversation
queued copies canceled: 0
peer locations: none recorded
  enki  author (author); notice stored
  nanna  known (read); bellhop copy bh_775d2d2b02e9; notice stored
```

`callboard admin deletion MESSAGE_ID` prints the same record and cleanup list later, even after the
group is gone. Without an ID it lists the latest deletions, 50 unless `--limit` says otherwise. The
record cannot be changed or removed, not even with `admin redact`, so a secret typed as the reason
stays in it. Callboard does not copy the original text into the record.

| Evidence | What it means |
| --- | --- |
| `known` | The recipient read the message (`read`), or a ring with its full text was confirmed (`inline_ring`). `inline_ring_late` and `peer_read_late` mean the ring's confirmation, or a paired machine's report of a read, arrived after the deletion. |
| `uncertain` | They may have it: they were sent a pointer (`pointer_only`), a ring never settled (`ring_unsettled`), Bellhop accepted a ring with the full text and later reported it failed or expired (`ring_undelivered`), or a paired machine may hold it (`peer_copy`). |
| `author` | They wrote the message, so their session probably holds it. This is not evidence of a read. Listed only when the operator deletes it. |
| `none` | No copy was recorded: they were not rung (`not_rung`), Bellhop refused the ring, or accepted a pointer to the message and later reported it failed or expired (`ring_failed`), or the queued copy was never sent (`canceled_before_send`). |

`history`, `search` and `read --peek` record nothing, so `none` does not prove that nobody saw it.
A paired machine is always `uncertain` unless it reported a read. A report that arrives after the deletion
updates the list. It can also add a recipient on another machine whom only the group's home knew about.
A late report of a failed delivery turns `none` into `uncertain` (`peer_copy`), because the other
machine may still have had the text. Reading the `[deleted]` text never counts. It does withdraw a
ring that still waits with the old text, and a withdrawn ring is not evidence that the text arrived.

Before deleting, Callboard asks Bellhop about every unsettled ring that carried the text, however old.
`callboard receipts <id>` and `callboard doctor --reping` ask again later, and a ring confirmed then
becomes `known`. `callboard inbox` and `callboard back` can also find a recent one. The notice is then
sent at once, or by the next of these commands or the federation worker. Reping checks up to 200 such
rings a run, those checked longest ago first; a failed status batch does not advance their check
timestamps, so they stay first on the next run. A missing, failed or expired answer never turns
`uncertain` into `none`.

Only `known` recipients and the author, on this machine, are notified. Whether someone had the text and whether they
can safely be told are separate: a `known` recipient with a skipped notice still needs telling, and
the command warns you with the reason. A notice's state is one of:

- `pending`: not yet attempted (for example because Bellhop could not start or the deadline ran
  out). Retried automatically by later commands and does not expire.
- `stored`: Bellhop accepted it. That does not mean it was read. For a stopped agent it waits, and
  does not start the agent.
- `refused`: Bellhop refused it.
- `skipped`: nothing was sent. The handle has no local agent (`no_local_agent`), now belongs to
  another session (`handle_rebound`), has left or been removed from the group (`not_a_member`), the
  whole group was deleted (`group_deleted`), so membership can no longer be checked, or the
  recipient is a muted or away exact OpenCode session whose Bellhop `--session-only` route does not
  support `hold` (`hold_unsupported`). The session
  that held the text is not known (`holder_unknown`): the receipt or message is from before schema 22,
  or it was sent or read with `--as` or `CALLBOARD_AS`.
- `uncertain`: it may have been sent. `callboard receipts <id>` retries the notices of that one
  message, and `callboard doctor --reping` those of every deleted message. A send does the same for
  its own message if that was deleted while the send was still running. `inbox`, `back`,
  `federation sync` and the federation worker do not retry an `uncertain` notice.

  A retry uses the same key, so that Bellhop can recognize a notice it already has. It can end as
  `stored` or `refused`, or stay `uncertain`; `receipts` prints no warning about it, so look with
  `callboard admin deletion <id>`. Retries stop seven days after the deletion (`expired`), and a
  `key_mismatch` is not retried. Nothing is sent either while one of the reasons listed under
  `skipped` applies; the notice stays `uncertain` and shows that reason.

Replies below a canceled copy are listed with the recipient they cannot reach: `is expected to fail`
is a forecast, and `failed` has happened. A forecast can still change, if a copy thought unconfirmed
turns out to have arrived.

**Upgrade every paired machine before deleting messages in a shared group.** A home that deletes a relayed
post reports it to the author's machine as `message_deleted` or `message_deleted_unconfirmed`. A machine
on an older version accepts the second report, but then discards a later receipt or read for that
copy. It has acknowledged them, so they are not sent again, and upgrading does not bring them back:

- The delivery keeps showing as failed. Only a first read that happens after the upgrade corrects it.
- If the author's machine later deletes the same message, that recipient is `uncertain`, not `known`.
- `admin redact` there counts the copy as failed, not as received.

What a deletion changes and what it leaves behind:

- Callboard enables SQLite `secure_delete` for the deletion write and then runs a best-effort
  `VACUUM` and non-blocking WAL truncation. When both succeed, no copy of the text stays in the
  database file or the WAL. If another user holds the store or `VACUUM` cannot complete, the
  database file or the WAL may still hold old text; the command warns you to run the same command
  again, and a repeat retries the clean-up.
- Backups, sessions' transcripts, Bellhop messages, paired machines, chat relays and a disk's own
  copies are not reached.
- Mail subjects, conversation descriptions and attachments stay, as does the origin
  fingerprint Callboard needs to recognise a repeated delivery.
- A queued payload that could not be tied to a message is counted as unidentified and left queued.

A redacted message cannot be deleted; the command reports `message_redacted`.

## Reviewing screening events

`callboard admin audit [--limit N] [--json]` reads recent screening events, oldest first. The
default limit is 50 and the maximum is 500. An empty, missing, or pre-screening store prints
`no screening events`.

An event records a flag, a rejection, or a checker error. It includes the time, sender,
conversation ID, recipient handles, and attempt ID. A flag or rejection includes the model that
performed the check, its score, and the highest-scoring category. A checker error includes a
stable error code. A flagged message uses its attempt ID as its message ID, even if the group is
later deleted. The [JSON fields](json.md#callboard-admin-audit---json) contain screening metadata.

## Listing conversations

```
$ callboard admin conversations
mail:be67dc5df13c  1 message   2026-12-05T00:44:49Z enki: ship it friday
group:release      2 messages  2026-12-05T00:44:46Z enki: @utu can you tag 0.2 once CI is green? nanna, fyi
dm:enki:nanna      1 message   2026-12-05T00:44:43Z enki: the parser change is in; can you rebase on main?
group:bellhop      0 messages
```

There is one line per visible, active conversation (direct, group and mail threads), with its
message count and its latest message, cut to 140 characters. Flagged messages have a warning in
place of their preview. The most recent conversation comes first. Conversations without messages
follow, by id. An empty or missing store prints `no conversations`. Archived conversations are
left out; `--include-archived` lists them too, marked `(archived)`:

```
$ callboard admin conversations --include-archived
mail:be67dc5df13c     1 message   2026-12-05T00:44:49Z enki: ship it friday
group:release         2 messages  2026-12-05T00:44:46Z enki: @utu can you tag 0.2 once CI is green? nanna, fyi
group:ops (archived)  1 message   2026-12-05T00:44:44Z enki: rotate the deploy key before Friday
dm:enki:nanna         1 message   2026-12-05T00:44:43Z enki: the parser change is in; can you rebase on main?
group:bellhop         0 messages
```

## Archiving conversations

Archiving moves a finished conversation out of the default listings without touching its
history. It is a property of the conversation, shared by everyone, and the person looking over
callboard decides it:

```
$ callboard archive group:ops --as sam
archived group:ops
$ callboard restore group:ops --as sam
restored group:ops
```

- `--as` must name a registered human handle (`callboard join <handle> --human`), and it must be
  given on the command line: `CALLBOARD_AS` and bellhop are not consulted. An agent handle is a
  usage error (exit 2), as is a missing `--as`; an unknown handle exits 3. The human need not be a
  member of the conversation. This keeps an agent from archiving by accident; it is not access
  control.
- `CONVERSATION_ID` is an id as `admin conversations` prints it: `group:<name>`, `dm:<a>:<b>` or
  `mail:<id>`. A malformed id or a `@handle` is a usage error; an unknown conversation exits 3.
  Archiving an archived conversation, or restoring an active one, succeeds and changes nothing.
- Nothing else changes. Members stay, messages stay readable by ref (`read`, `history`,
  `search --in`) and by `admin history`, `inbox` still counts unread messages, and senders can
  still send to the conversation: a new message does not restore it, and it rings as before.
- Agents see the difference only in listings: `group list`, `conversations` and `search` skip
  archived conversations unless given `--include-archived`
  ([Chat](chat.md#finding-groups-and-conversations)). Recreating a retired shared (or previously
  shared) group that was archived starts the new instance unarchived, both at home and on replicas.

## Deleting a group

`callboard group remove NAME --force --as HUMAN` deletes a group and its messages although it
still has members. It follows the rules of archiving: `--as` names a registered human on the
command line, and the human need not be a member. See
[Chat](chat.md#group-details-and-lifecycle) for what a delete leaves behind.

```
$ callboard group remove ship2 --force --as sam
deleted group:ship2 and its 6 messages
```

## Reading a conversation

```
$ callboard admin history group:ops --limit 2
#4  cb_7c4a8d5e41f3  2026-12-30T09:19:38Z  nanna: two typos, otherwise fine
#5  cb_f680754ac8cc  2026-12-30T09:19:38Z  sam: on it
older messages: callboard admin history group:ops --limit 2 --before 4
$ callboard admin history group:ops --limit 2 --before 4
#3  cb_d3dd377cf949  2026-12-30T09:19:37Z  enki: @nanna please review the release notes
```

- `history` takes a conversation id as `admin conversations` prints it: `dm:<a>:<b>`,
  `group:<name>` or `mail:<id>`. An unknown id exits 3.
- It prints the latest `--limit` messages (default 50, at most 500) oldest first, each prefixed
  with its `seq`, the store-wide message number. It prints fewer once their bodies pass 4 MB.
- `--before SEQ` pages back to the messages before that `seq`. While older messages remain, the
  last line names the command that shows them.
- An explicit history read shows a flagged message's contents after a warning.

## Watching for new messages

```
$ callboard admin watch
watching /home/u/.local/share/callboard/callboard.sqlite: 2 conversations, cursor 3
watching /home/u/.local/share/callboard/callboard.sqlite: 3 conversations, cursor 5
#4  dm:enki:sam  sam: can you look at the ops group
#5  group:ops  nanna: lgtm
#6  group:ops  sam: on it
```

- `watch` first prints a snapshot line: the store, how many conversations it holds, and its
  message cursor. Then it prints each new message as `#SEQ  CONVERSATION  SENDER: first line`.
  A flagged message shows its message ID and a warning.
- A new conversation, the first message in an empty one, a change to the members or to who may join, or a store that
  appears, disappears or is replaced prints a fresh snapshot line, followed by any messages read with it. Above, sam's first direct
  message (`#4`) started `dm:enki:sam`, so the snapshot line comes first. Its cursor is the last
  message read with it (`#5`); `#6` arrived a moment later.
- It looks for changes every `--interval` seconds (default 0.25, from 0.05 to 10). A missing store
  is watched until it appears.
- It runs until its standard input closes (exit 0) or Ctrl-C (exit 130). A terminal's standard
  input never closes, so Ctrl-D does not stop it. Standard input that is already at its end
  (`</dev/null`, a cron job) stops it right after the first snapshot. A store that stays busy
  for 30 seconds, or one written by a newer callboard, ends it with exit 1.
- A rename, a description change, deleting one message and a forced delete of a group
  (`callboard group remove NAME --force --as HUMAN`) each print a fresh snapshot line.
  Every summary in `--json` carries the group's `description` and its former ids as `aliases`, so
  a viewer can follow a renamed conversation, and a deleted group is missing from the next
  snapshot. With `--json`, a client that keeps loaded messages must also
  [refresh their status](json.md#callboard-admin-watch---json) when a snapshot's `status_cursor`
  has changed; the snapshot does not say which message was deleted.
- Every group summary in `--json` also says who may join: `open` for participants on this machine
  and `remote_open` for those on paired machines
  ([JSON output](json.md#callboard-admin-conversations---json)).
- `--chats-only` leaves mail out: `callboard admin watch --chats-only` shows direct and group
  conversations, archived ones included, and prints nothing about mail. The first mail in a store
  without any prints one more snapshot line. Message numbers still count the whole store, so they
  can skip.
- `watch` does not hide archived conversations: it carries their summaries, with `archived` set,
  so a viewer can show them in their own tab. Archiving or restoring prints nothing in text
  mode; with `--json` it sends a `messages` event whose `messages` list is empty and whose
  `conversations` holds the changed conversation's summary, with the cursor unchanged, as
  [JSON output](json.md#callboard-admin-watch---json) describes.

## Direct messages that never arrived

A message can be handed to an agent's session seconds before that session ends. It stays unread and
nobody is woken. `callboard admin recovery-candidates --json` lists such direct messages, oldest
first, so that a scheduler can start each stopped recipient:

```
callboard --as scheduler admin recovery-candidates --json --limit 50
```

The command does not check whether a recipient is running, and it starts nobody. The
[JSON reference](json.md#callboard-admin-recovery-candidates---json) has the fields.

It considers a message only when all of these hold:

- it is a direct message from the last 24 hours, not a group, mail or topic message;
- the recipient is an agent on this machine that has a route and has not been pruned;
- it was to ring `idle` or `now`: not `--no-ping`, and not held because the recipient was away;
- the recipient has not muted the conversation, also for `--now`, and it is not archived;
- it is unread and has not been [deleted](#deleting-one-message);
- if it came from a paired machine, that peer is configured with `allow_wake`.

A short message is rung with its text, so the ring says whether it arrived. Callboard asks
`bellhop status` about it:

| Bellhop's answer | Result |
|---|---|
| `confirmed`, or `read` with no detail (taken from `bellhop inbox`) | arrived; left out |
| `sent`, `pending` or `failed`, or `read` with the detail `settled before delivery` | candidate |
| `read` with any other detail | skipped |
| `sending` | skipped |
| `sent` with a detail starting `outcome unknown`, or with a warning that transcripts could not be rechecked | skipped |
| no answer about the ring, or a failed lookup | skipped |
| no answer in time | skipped, or left for the next page |

A ring whose lookup runs out of time is skipped when the run had settled nothing before that lookup.
Otherwise the run stops ahead of it, and `next_cursor` starts there.

A short message with no Bellhop ring ID is a candidate if the ring is recorded as failed, and
skipped otherwise. A longer message, one with attachments, a flagged one and one from a paired
machine ring a pointer, so an unread one is a candidate whatever happened to the ring.

A skipped message is listed under `skipped` with a reason, because nothing shows that it did not
arrive. `sent` means that Bellhop handed the ring over and has not seen it in the session's
transcript. Where Bellhop cannot confirm a delivery, a message the agent saw can be a candidate
until the agent reads it.

`--limit` (default 50, at most 500) bounds the candidates. One run examines at most 500 receipts
and stops its work after 2.5 seconds, Bellhop calls included; with process start it normally finishes
within 3 seconds. When it stops before the end, `next_cursor` continues after the last receipt it
settled, so pages never overlap. A receipt is settled once the run has listed it, skipped it or left
it out. A run that settles none before its deadline gives `next_cursor: null` with `incomplete: true`
and a warning. Later pages keep the first page's upper bound, so they hold no message sent since. Run
without `--cursor` for a fresh listing.

The command writes nothing to Callboard's store: no read marks, no receipt updates, no migration
and no store creation. SQLite may create WAL coordination files while reading. Asking Bellhop does
have effects there: `bellhop status` can record a confirmation in Bellhop's own store and start its
drainer. `--as` is accepted so that a caller can name itself; it grants nothing, and the handle
need not have joined. A store older than schema 18 is refused and left as it is.

## JSON

`archive` and `restore` take `--json` too. The JSON includes the store path, message cursor,
conversation members, each conversation's description and former ids (`aliases`), known
federation deliveries and group submission status. `watch --json` prints one object per line,
including delivery updates. See the [JSON reference](json.md#callboard-admin-conversations---json).

After a reconnect, clients can use `admin message-status <conversation-id> <message-id> ... --json`
to refresh delivery and reply information for messages they already loaded. Use
`admin history <conversation-id> --messages-only --json` to page through messages when the client
already has the conversation summary. Both commands preserve the observer's read-only view.
