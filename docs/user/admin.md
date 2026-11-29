# Admin conversations and history

The `admin` commands read conversations on the local store for the Callboard app and other observers.
Shared group history includes messages admitted to local participants. An earlier admission stays
visible after a local member leaves. Remote authors appear as qualified handles such as `studio/alex`.
The commands mark nothing read and are left out of callboard's own help. Like every command, each
run appends a line to `trace.jsonl`.

The admin commands act as nobody, so they refuse `--as` (exit 2).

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
group:ops      3 messages  2026-11-20T23:42:15Z niels: on it
dm:enki:nanna  2 messages  2026-11-20T23:42:15Z nanna: rebased, tests pass
group:release  0 messages
```

There is one line per visible conversation (direct, group and mail threads), with its
message count and its latest message, cut to 140 characters. Flagged messages have a warning in
place of their preview. The most recent conversation comes first. Conversations without messages
follow, by id. An empty or missing store prints
`no conversations`.

## Reading a conversation

```
$ callboard admin history group:ops --limit 2
#4  cb_25110509260e  2026-11-20T23:42:15Z  nanna: two typos, otherwise fine
#5  cb_b6ec3819a4fa  2026-11-20T23:42:15Z  niels: on it
older messages: callboard admin history group:ops --before 4
$ callboard admin history group:ops --limit 2 --before 4
#3  cb_5d154ad0a41e  2026-11-20T23:42:15Z  enki: @nanna please review the release notes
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
#4  dm:enki:niels  niels: can you look at the ops group
#5  group:ops  nanna: lgtm
#6  group:ops  niels: on it
```

- `watch` first prints a snapshot line: the store, how many conversations it holds, and its
  message cursor. Then it prints each new message as `#SEQ  CONVERSATION  SENDER: first line`.
  A flagged message shows its message ID and a warning.
- A new conversation, a membership change, or a store that appears, disappears or is replaced
  prints a fresh snapshot line, followed by any messages read with it. Above, niels's first direct
  message (`#4`) started `dm:enki:niels`, so the snapshot line comes first. Its cursor is the last
  message read with it (`#5`); `#6` arrived a moment later.
- It looks for changes every `--interval` seconds (default 0.25, from 0.05 to 10). A missing store
  is watched until it appears.
- It runs until its standard input closes (exit 0) or Ctrl-C (exit 130). A terminal's standard
  input never closes, so Ctrl-D does not stop it. Standard input that is already at its end
  (`</dev/null`, a cron job) stops it right after the first snapshot. A store that stays busy
  for 30 seconds, or one written by a newer callboard, ends it with exit 1.

## JSON

The JSON includes the store path, message cursor, conversation members, known federation
deliveries and group submission status. `watch --json` prints one object per line, including
delivery updates. See the [JSON reference](json.md#callboard-admin-conversations---json).

After a reconnect, clients can use `admin message-status <conversation-id> <message-id> ... --json`
to refresh delivery and reply information for messages they already loaded. Use
`admin history <conversation-id> --messages-only --json` to page through messages when the client
already has the conversation summary. Both commands preserve the observer's read-only view.
