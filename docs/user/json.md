# JSON output

Commands with `--json` print exactly one JSON object on stdout. The streaming
`admin watch` command prints one object per line. Under `federation`, use `sync --json`
for directory refresh and outbox results. The worker reports through service logs.
Diagnostics go to stderr, prefixed `callboard: `. The contract below is `schema_version` 1.

## Envelope

Success:

```json
{"schema_version": 1, "status": "ok", "warnings": [], "...": "command fields"}
```

`warnings` holds non-fatal problems as strings. Text mode prints warnings to stderr.
Some commands also print them there in JSON mode.

Failure:

```json
{
  "schema_version": 1,
  "status": "error",
  "exit_code": 3,
  "error": {"code": "not_a_member", "message": "'utu' is not a member of group:ops"}
}
```

When a send command stored its message and then failed (the store became unwritable while
recording ping results, for example), the error envelope also carries the stored `message` in the
send shape below, with empty `receipts`. A failed session selection can include discovery
`warnings` alongside the error. Keys are snake_case. Times are ISO-8601 UTC (`2026-11-14T09:00:00Z`).

Usage errors use this envelope too. If you use `--` to end option parsing, put `--json` before
it. A literal `--json` after `--` does not select JSON output.

## Exit codes and error codes

| Exit | Meaning | `error.code` values |
|---|---|---|
| 0 | ok | — |
| 1 | failure | `attachment_missing`, `bellhop_failed`, `doctor_failed`, `federation_failed`, `group_closed`, `group_exists`, `group_limit`, `handle_taken`, `internal_error`, `invalid_environment`, `message_deleted`, `message_redacted`, `no_active_recipients`, `outbox_capacity`, `schema_too_new`, `screening_input_too_large`, `screening_rejected`, `screening_unavailable`, `store_unavailable` |
| 2 | usage | `invalid_config`, `usage` |
| 3 | not found or ambiguous | `attachment_not_found`, `conversation_not_found`, `identity_ambiguous`, `identity_not_found`, `message_not_found`, `not_a_member`, `not_in_session`, `session_ambiguous`, `session_field_missing`, `session_not_found`, `unknown_handle` |
| 4 | no usable route | — (never returned: ordinary pings pass `--or-hold`, and exact-session pings turn `no_route` into a warning with ring state `failed`) |
| 5 | hls unavailable | `hls_unavailable` |
| 130 | interrupted | `interrupted` |

- `bellhop_failed`: bellhop is missing from `PATH`, timed out, printed no `schema_version` 1
  JSON, or reported an error that is neither "not in a session" nor "hls unavailable".
  `prune` also uses this code for a malformed or incomplete Bellhop inventory.
- `not_in_session`: `bellhop whoami` found no session for the caller (`join` fails
  with it).
- `identity_not_found`: the caller's session has not joined, or Bellhop did not return a usable
  report matching the unnamed native session requested by a claim. For an unjoined session, the
  message includes a join hint.
- `identity_ambiguous`: more than one handle is routed to the caller's session, or bellhop places
  the caller in more than one live session; pass `--as`.
- `unknown_handle`: `--as`, `$CALLBOARD_AS`, a recipient or a group member names no active participant
  (for a missing local DM recipient, also when `bellhop agents --json --read-only` does not show an
  exact unambiguous `configured: true` agent or returns unusable evidence),
  or `federation sync` or `federation authorized-key` names an unconfigured peer.
- `no_active_recipients`: a mail reply has zero other active thread members.
- `session_not_found`: a command required one live session and the filters matched none.
- `session_ambiguous`: a command required one live session and the filters matched multiple.
  The error envelope includes `candidates` with each session's ID, title and working directory.
- `session_field_missing`: the sole matched live session lacks the field requested by `--field`.
- `store_unavailable`: the store cannot be created, opened, written or migrated.
- `schema_too_new`: the store was written by a newer callboard.
- `internal_error`: an unexpected failure; the message names the Python exception. Please report
  it.
- `invalid_config`: `config.toml` cannot be parsed, has an invalid value, or has a key callboard
  does not know (the message names it).
- `group_closed`: `group join` named a group that was not created with `--open`; a member has to
  run `group add`.
- `group_limit` means the operation would exceed the active-member limit for a shared group.
- `outbox_capacity` means the store's outgoing queue is full. Sync peers to clear space before
  retrying the command.
- `handle_taken`: `join --human` named an agent's handle whose route still resolves in bellhop
  (a live session or a configured agent; for an active handle, any agent name bellhop lists; also
  when bellhop cannot say or the handle changes during the check), or an agent join conflicts with an existing route or a stale `--replace-route`, or `join` from an agent
  session named a human's handle, or first-contact DM admission for a configured agent hits a route
  or concurrent join conflict.
- `attachment_missing`: an attachment row exists but its file in `attachments/` is gone or cannot
  be read.
- `screening_rejected`: the score reached the rejection threshold. Group descriptions, away notes
  and deletion reasons are also rejected when the score reaches the flag threshold.
- `screening_unavailable`: screening could not complete. `screening_failure` identifies the
  failure, for example `timeout`.
- `screening_input_too_large`: the send exceeds the screening input limits.
- `message_deleted`: `admin redact` named a message that was deleted.
- `message_redacted`: `delete` or `admin delete` named a message that was redacted.
- An `--attach` path that is missing, not a regular file, unreadable or over the size limit is
  `usage` (exit 2). All paths are checked before the first file is copied, and a path refused there
  leaves no message and no file in the store. A file that fails later, while it is copied, is also
  `usage` and no message is stored, but [files copied before it can stay](chat.md#attachments).

## Shared objects

A participant:

```json
{"handle": "enki", "kind": "agent", "route": "enki", "created_at": "2026-11-14T09:00:00Z"}
```

`kind` is `agent` or `human`. `route` is the bellhop target (an agent name or session id), or
`null` for humans.

An away:

```json
{"handle": "utu", "note": null, "ends_at": "2026-12-07T17:52:41Z", "started_at": "2026-12-07T15:52:41Z"}
```

`note` is the away note or `null`. `ends_at` is when away ends on its own, or `null` when it lasts
until `back`. `started_at` is when `away` ran. Away that has ended is never shown.

A message:

```json
{
  "id": "cb_1a91fcdaf275",
  "conversation_id": "mail:da136dcb2479",
  "sender": "robin",
  "body": "on it",
  "parent_id": "cb_26da3b30eeb7",
  "created_at": "2026-12-30T09:19:38Z",
  "attachments": [
    {"id": "at_33a8abc41094", "filename": "pixel.png", "media_type": "image/png", "size": 70,
     "path": "/home/u/.local/share/callboard/attachments/6b7f…"}
  ]
}
```

`attachments` lists the files sent with the message, in the order given; `path` is the stored
copy, which `attachment get` also prints. `conversation_id` is `dm:<a>:<b>` (handles sorted), `group:<name>` or `mail:<id>`.
Flagged messages include `flagged: true`. Deleted messages include `deleted: true`, and their `body`
is the text that replaced the original.

A thread reply carries `thread_id`, the id of its thread's root; other messages leave it out, as
does a reply whose root the caller cannot read ([Threads](chat.md#threads)). In `read` and
`history`, a root with replies carries a summary:

```json
"replies": {"count": 1, "latest_at": "2026-12-09T23:36:51Z", "latest_sender": "nanna"}
```

Remote handles can be qualified as `machine/handle`, and remote groups use
`group:machine/name`. A shared group message can carry `group_position`, its integer position
assigned by the home. A remote group post can also carry the home's acknowledgement in
`submission`.

A conversation, as listed by `inbox`:

```json
{"ref": "@enki", "id": "dm:enki:nanna", "kind": "dm", "name": null, "subject": null, "project": null}
```

`ref` is what `read` and `history` accept: `@<other handle>` for a direct conversation, otherwise
the id itself.

## `callboard who --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "you": "enki", "you_from": "session",
 "participants": [participant, ...]}
```

`you` is the caller's handle, or `null` when the caller cannot be resolved. `you_from` says how it
was found: `"--as"`, `"CALLBOARD_AS"` or `"session"` (`bellhop whoami`), or `null` with `you`. In that case,
ambiguity, an hls outage or a bellhop failure is reported in `warnings`. `participants` lists active local
participants sorted by handle; each one adds `away`, an away object or `null`.

With federation configured, `peers` lists the directory cache for each configured peer.
`name` is the machine name and `last_refresh` is the most recent successful refresh, or
`null` before the first one. Each remote participant has a qualified `handle` and a `kind`.

```json
{"schema_version": 1, "status": "ok", "warnings": [], "you": "sam", "you_from": "--as",
 "participants": [{"handle": "sam", "kind": "agent", "route": "laptop-route",
                   "created_at": "2026-11-14T09:00:00Z", "away": null}],
 "peers": [
   {"name": "shed", "last_refresh": "2026-11-14T09:00:00Z",
    "participants": [{"handle": "shed/sam", "kind": "agent"}]},
   {"name": "studio", "last_refresh": "2026-11-14T09:00:00Z",
    "participants": [{"handle": "studio/sam", "kind": "agent"}]}
 ]}
```

## `callboard away [note] --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "away": {"handle": "utu", "note": null, "ends_at": "2026-12-07T17:52:41Z", "started_at": "2026-12-07T15:52:41Z"}}
```

`away` is the caller's away as stored. A note that screening flags or rejects is refused with
`screening_rejected`, like a group description, and nothing is stored.

## `callboard back --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "handle": "nanna", "was_away": false, "unread": 3, "unread_conversations": 3}
```

`was_away` is `true` when an away was in effect and `back` ended it. `unread` counts unread
messages and `unread_conversations` the conversations they are in, as `inbox` would list them.

## `callboard federation sync [PEER] --json`

Sync first processes pending remote notifications on this machine, then refreshes directories and
drains outgoing work for the selected peer or all configured peers. `peers` has one result per
selected peer. Each result's `peer` names the machine and `status` describes the directory
refresh. A `refreshed` result has `last_refresh` and the number of cached `participants`.
A `failed` result has an `error` with `kind`, `code` and `message`.
`kind` is one of `dial`, `ssh`, `timeout`, `protocol`, `rejected` or `temporary`.

When there is outbox activity or work remains, the peer result also has `outbox` counts.
`completed` is the number of acknowledgements settled, `failed` counts work that settled
with a failure, and `queued` is the number of remaining work items. A batch that hits an
exchange error — stopping the batch, or deferring `group_edit` or `group_metadata` while
receiver screening is unavailable — can also have `outbox.error`, with `kind`, `code` and
`message`.
When the home permanently refuses queued membership changes, `outbox.membership_rejections`
lists the refused requests from this batch. Each entry has the request `id`, the `action`
(`join`, `add` or `remove`), the qualified `group` and `target`, and the refusal code in
`error`. When the home permanently refuses queued group renames or descriptions,
`outbox.edit_rejections` lists them with `id`, `action` (`rename` or `describe`), `group`,
`error`, and `name` (the qualified target name for `rename`, or `null` for `describe`).
When a replica permanently refuses a `group_metadata` update (for example with `group_conflict`
because the replica still holds that name under another conversation or alias),
`outbox.metadata_rejections` lists it with `group`, `name` (the refused target name) and
`error`; rename the group to another name to clear the conflict. Description text is never
included in any rejection list. Check worker logs for rejections handled by the worker.

`notifications` counts pending remote notices that Bellhop accepted or refused, and is
present if that count is positive or notice attempts produced warnings. A queued item can
remain after a successful sync because each batch is bounded or an item is waiting for a
dependency or receiver capacity.

```json
{"schema_version": 1, "status": "ok", "warnings": [],
 "peers": [{"peer": "laptop", "status": "refreshed", "last_refresh": "2026-11-14T09:00:00Z",
            "participants": 1}],
 "notifications": 1}
```

A directory failure, permanently failed outbox work, or an outbox exchange error can
produce the `federation_failed` envelope and exit 1. The envelope still carries `peers`,
`warnings` and any `notifications` count. Inspect each peer's directory and outbox results
before deciding what needs to be retried. For example, the outbox to studio drained even
though the refresh of shed failed.

```json
{"schema_version": 1, "status": "error", "exit_code": 1,
 "error": {"code": "federation_failed", "message": "could not complete federation sync"},
 "peers": [
   {"peer": "shed", "status": "failed",
    "error": {"kind": "dial", "code": "dial", "message": "host offline"}},
   {"peer": "studio", "status": "refreshed", "last_refresh": "2026-11-14T09:00:00Z",
    "participants": 1, "outbox": {"completed": 1, "failed": 0, "queued": 0}}
 ], "warnings": []}
```

An invalid peer name is `usage` (exit 2). A valid peer name missing from an existing
federation configuration is `unknown_handle` (exit 3).

Here the directory refresh succeeded and the home refused a queued edit.

```json
{"schema_version": 1, "status": "error", "exit_code": 1,
 "error": {"code": "federation_failed", "message": "could not complete federation sync"},
 "peers": [
   {"peer": "laptop", "status": "refreshed", "last_refresh": "2026-11-14T09:00:00Z",
    "participants": 1, "outbox": {
      "completed": 0, "failed": 1, "queued": 0,
      "membership_rejections": [
        {"id": "9c026dc0f2d3464eb6c0c4288fb63846", "action": "add", "group": "group:laptop/ops",
         "target": "laptop/ghost", "error": "unknown_handle"}
      ]
    }}
 ], "warnings": []}
```

A refused queued rename appears in `outbox.edit_rejections`:

```json
{"schema_version": 1, "status": "error", "exit_code": 1,
 "error": {"code": "federation_failed", "message": "could not complete federation sync"},
 "peers": [
   {"peer": "laptop", "status": "refreshed", "last_refresh": "2026-12-26T19:05:33Z",
    "participants": 1, "outbox": {
      "completed": 0, "failed": 1, "queued": 0,
      "edit_rejections": [
        {"id": "41d8f20e0783479ab32c808bdb1908d3", "action": "rename",
         "group": "group:laptop/ship2", "error": "group_exists", "name": "laptop/taken"}
      ]
    }}
 ], "warnings": []}
```

## `callboard sessions --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "sessions": [{"session_id": "2e2042a9-937c-4e03-ba25-74b5ba14a58f", "harness": "claude", "title": "alpha", "cwd": "/work/alpha", "handle": null, "reachable": true, "reachability_checked": true}]}
```

`sessions` contains all the live sessions matching the exact filters. It is empty when none
match. `title`, `cwd`, and `handle` can be `null`. When `reachability_checked` is `false`,
`reachable` is `false` and the route is unchecked. When Callboard falls back to filtering an
older Bellhop listing, warnings prefixed with `unfiltered bellhop sessions` describe the full
listing.

## `callboard invite --session <id> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "invitation": {"id": "ci_8f9ff3e593ae", "sender": "lead", "session_id": "2e2042a9-937c-4e03-ba25-74b5ba14a58f", "recipient": null, "body": "crew invite from @lead. Run crew join lead.", "created_at": "2026-11-29T10:00:16Z"}, "receipts": [{"recipient": null, "ping": "idle", "effective_ping": "idle", "ping_state": "confirmed", "bellhop_id": "bh_000000000001", "inline": false, "read_at": null}]}
```

`recipient` records the Callboard handle at send time or the invited session's first join.
It is `null` until a handle is recorded. Access follows the original `session_id`.

The receipt describes the pointer that Bellhop delivers through `bellhop send --session-only`
(without `--wake` or `--or-hold`). `ping` is the requested urgency (`idle`). `effective_ping` is
the urgency recorded by Bellhop (normally `idle`; `null` until Bellhop accepts a message). The
receipt records `read_at` when the invited session first retrieves the text with `read` without
`--peek`. Callboard records that time before writing the body to stdout.

Exit 0 means the invitation was stored. Delivery failures appear in `warnings` and the receipt,
with no fallback to ordinary target resolution: a stale session (`target_not_found`), unavailable
route (`no_route`), or mismatched target sets `ping_state` to `failed` with `bellhop_id` and
`effective_ping` `null`; an older Bellhop that rejects `--session-only` (`usage`) or a transient
error leaves `ping_state` `pending` with `bellhop_id` `null` for `callboard doctor --reping`. A
store error or interruption while recording the ring after the invitation was committed includes
`invitation` in the error envelope. Its `id` identifies the saved invitation.

`callboard receipts <invitation-id> --json` uses the same envelope. It checks Bellhop for
pending delivery within 15 minutes of creation. For older invitations, it returns the
stored delivery state and the latest saved `recipient` and `read_at`.
`callboard read <invitation-id> --json` returns `invitation` and `peek`.

## `callboard join <handle> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "participant": {"handle": "enki", "kind": "agent",
 "route": "enki", "created_at": "2026-11-14T21:06:17Z"}, "previous": null, "displaced": []}
```

`participant` is the handle as joined. `previous` is the same handle as it was before, or `null`
for a new one. `displaced` lists other handles this session held, which lose their route.
`warnings` repeats what the text mode prints on stderr about them. A route conflict returns
`handle_taken` with `handle`, `current_route`, `requested_route`, and `expected_route`; the
last three can be null when no route exists or was expected. For `--native-session`, `<id>` must be
a canonical lowercase UUID (Claude, Codex, Pi or Antigravity) or an OpenCode root ID matching
`^ses[A-Za-z0-9_-]+$`; both creation and retry return `previous: null` and an empty `displaced` list.
For OpenCode, retry requires verified native provenance on the active pair so an existing named
participant with the same route string is never promoted. A reservation conflict returns
`handle_taken` with `handle` and `requested_route`.

## `callboard autojoin --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "outcome": "joined", "handle": "demo", "route": "2e20ffff-0000-4000-8000-000000000002", "existing": false, "away_ended": false, "group": {"name": "demo", "conversation": "group:demo", "status": "created"}, "reason": null, "note": "This session joined callboard as `demo` and created its project group `group:demo`."}
```

`outcome` is one of `joined`, `already_joined`, `skipped`, `not_in_session`, `conflict` or
`failed`. `handle` and `route` identify the active participant when joined or already joined, and
are `null` otherwise. `existing` is `true` when the session already held its handle before
`autojoin` ran. `away_ended` is `true` when `autojoin` ended an active away status (recipients configured under
`[[away.allow_group_rings]]` keep their away status across startup, so `away_ended` is `false`
until `callboard back` runs). `group` is
`null` when no project group was attempted, or `{"name", "conversation", "status"}` with `status`
one of `joined`, `created`, `closed` or `failed`. `reason` gives a machine-readable code for
non-joining outcomes (`disabled`, `skip_rule`, `not_a_git_checkout`, `invalid_handle`,
`not_in_session`, `handle_taken`, `timeout`, or a Callboard error code), or `null`. `note` is the
advisory message without the `Callboard: ` prefix.

All startup outcomes exit `0` so harness hooks can deliver the advisory note. CLI usage errors
(including `--as`) and malformed `config.toml` (`invalid_config`) exit `2` with the standard error
envelope in `--json` mode; without `--json`, a malformed `config.toml` fails closed before
registration, prints the selected harness advisory and exits `0`.

## `callboard prune --dry-run --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "dry_run": true, "cutoff": "2026-11-22T10:07:43Z", "participants": [{"handle": "displaced", "last_active_at": "2026-11-20T10:07:42Z"}, {"handle": "old-reviewer", "last_active_at": "2026-11-20T10:07:42Z"}]}
```

`cutoff` is seven days before the command's start, in UTC and inclusive. With `--dry-run`,
`participants` lists eligible local agent handles: inactive at or before `cutoff`, with no readable
unread messages, no unread non-failed linked invitations, no live, starting, or configured Bellhop
route, and no exact configured Bellhop agent name. An apply run sets `dry_run` to `false`, rechecks
unread state, linked invitations, activity, and route atomically at write time, and lists the
handles it deactivated. Both lists are sorted by handle. Any missing, malformed, or incomplete Bellhop inventory stops
the sweep before applying (`bellhop_failed`, exit `1`, or `hls_unavailable`, exit `5`), including
when all candidate routes are `null`.

## `callboard group create|join|add|remove|leave … --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:release", "name": "release",
 "project": "callboard", "description": "release train", "open": false, "members": ["enki", "nanna"]}
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:ops", "handle": "utu", "joined": true}
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:release", "handle": "robin", "added": true}
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:release", "handle": "robin", "group_deleted": false}
```

In these results, `conversation` is a conversation id string at the top level. The send output
below has the id at `message.conversation` and `group info` at `group.conversation`; the shared message
object names it `conversation_id`, and `admin history` puts a whole summary in its top-level
`conversation`. `create` returns the group's name, project,
description (`null` when none), whether it is `open`, and sorted members; with `--remote-open` it adds
`"remote_open": true`, and otherwise leaves the field out. `join` says whether the caller was added (`false` when
it was already a member); a closed group fails with `group_closed` (exit 1) and a missing one
with `conversation_not_found` (exit 3). `add` says whether the handle was added
(`false` when it was already a member). `remove` and `leave` say whether the group was deleted
because its last member left; `leave` names the caller as `handle`.

`group remove NAME --force --as HUMAN` has no `handle` and returns how many messages went with
the group:

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:x", "group_deleted": true, "messages": 0}
```

A missing `--as`, or an agent handle, is `usage` (exit 2); an unknown group is
`conversation_not_found`.

An edit queued for a remote group's home returns `conversation`, `handle`,
`queued: true`, and an `id` for the request. Use the ID to match any later refusal in
the sync result or worker log.

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:laptop/ops",
 "handle": "laptop/ghost", "queued": true, "id": "9c026dc0f2d3464eb6c0c4288fb63846"}
```

## `callboard group describe <name> <text> --json` and `group rename --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:release", "description": "cut and tag 0.2"}
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:ship", "previous": "group:release", "aliases": ["group:release"]}
```

`describe` returns the stored description, or `null` after an empty text cleared it. A
description over 1,000 characters is `usage` (exit 2); one that screening flags or rejects is
`screening_rejected` (exit 1) and is not stored. `rename` returns the new id as `conversation`,
the group's previous canonical id as `previous` and every former id of the group, sorted, as `aliases`. A
name that is taken or reserved by another group's former name is `group_exists` (exit 1).

On a remote group, both commands queue the change at its home and return `queued: true` and the
request `id` (`new_name` is the qualified target name for `rename`, and `description` is the
cleaned text or `null` for `describe`). Match any later refusal by `id` in
`outbox.edit_rejections` or worker logs.

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:laptop/release", "description": "cut and tag 0.2", "queued": true, "id": "60a7e2c38bbf42b48f86307306e6cd3c"}
{"schema_version": 1, "status": "ok", "warnings": [], "conversation": "group:laptop/release", "new_name": "laptop/ship2", "queued": true, "id": "17e18e55262344c88a7b94acf173c989"}
```

## `callboard group info <name> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "group": {"conversation": "group:release",
 "name": "release", "description": null, "project": "callboard", "open": false, "joined": true,
 "created_by": "enki", "created_at": "2026-12-07T09:05:51Z", "archived": false,
 "members": ["enki", "nanna", "utu"], "aliases": ["group:ship"], "messages": 5, "attention": "all"}}
```

`aliases` lists former ids. `members` and `attention` are `null` for an open group the caller has
not joined; a closed group the caller is not in, or a retired shared (or previously shared) group,
is `conversation_not_found` (exit 3). `attention` is the caller's effective level. `messages`
counts only posts of the active group instance (excluding retired earlier generations): purely
local groups and locally recreated unshared groups report the active instance's total count, while
active shared groups count only active-instance posts readable by the caller (including for
unjoined `--open` callers: `0` for never-members, or prior readable posts from the active instance
for former members). Recreating a retired archived group starts with `"archived": false`, both at
home and on replicas.

## `callboard attention [<ref> [<level>]] --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "ref": "group:release", "conversation_id": "group:release", "level": "all", "default": false}
{"schema_version": 1, "status": "ok", "warnings": [], "settings": [{"ref": "@enki", "conversation_id": "dm:enki:utu", "level": "mute"}, {"ref": "group:release", "conversation_id": "group:release", "level": "all"}]}
```

With a ref, the object has the effective `level` (`all`, `mentions` or `mute`) and whether it is
the kind's `default`. Without one, `settings` lists the levels the caller changed, by ref.

## `callboard attachment get <attachment-id> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "attachment": {"id": "at_296f71e85086",
 "filename": "notes.txt", "media_type": "text/plain", "size": 6,
 "path": "/home/u/.local/share/callboard/attachments/5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03"},
 "out": null}
```

`attachment` is the shared attachment object. `out` is the absolute path the `--out` copy was
written to, or `null` without `--out`.

## `callboard log --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [],
 "file": "/home/u/.local/share/callboard/trace.jsonl",
 "events": [
   {"at": "2026-11-29T10:36:43.298Z", "pid": 49426, "event": "sent", "message": "cb_9e6cc0d37a7b",
    "conversation": "dm:enki:nanna", "sender": "enki",
    "receipts": [{"recipient": "nanna", "ping": "none", "ping_state": null,
                  "bellhop_id": null, "inline": false, "read_at": null}]},
   {"at": "2026-11-29T10:36:43.300Z", "pid": 49426, "event": "command",
    "argv": ["dm"], "exit": 0, "ms": 7}
 ]}
```

`events` holds the last N (`-n`, default 40) trace events that contain every TEXT, oldest first.
A `command` event has `exit`, `ms` and `code` when it failed. The private commands listed in
[Getting started](getting-started.md#files-and-configuration) store only their canonical operation
in `argv`. Other recognized traced commands also carry `argv`, `cwd`, `as` when set, and `error`
when they fail. A `sent` event has `message`, `conversation`, `sender`, `receipts` (the shared
receipt objects as they stood after the ring), `flagged` for flagged messages, and `warning_count`
when a send has warnings. An `invited` event records the invitation ID, target session, delivery
state and warning count. A `settle` event records one `bellhop settle` call: `messages`,
`bellhop_ids`, the `states` bellhop answered in the same order, and `error` when the call failed or
`unsupported` when bellhop has no `settle`. The fields are for people and may grow.

## `callboard doctor --json`

```json
{
  "schema_version": 1,
  "status": "ok",
  "warnings": [],
  "checks": [
    {
      "name": "data_dir",
      "status": "ok",
      "detail": "/home/u/.local/share/callboard"
    },
    {
      "name": "store",
      "status": "ok",
      "detail": "schema version 23, 6 participants"
    },
    {
      "name": "bellhop",
      "status": "ok",
      "detail": "/home/u/.local/bin/bellhop"
    },
    {
      "name": "routes",
      "status": "warn",
      "detail": "1 of 5 routes not listed in this snapshot"
    },
    {
      "name": "config",
      "status": "ok",
      "detail": "/home/u/.config/callboard/config.toml absent; using the defaults"
    }
  ],
  "unresolved": [
    {
      "handle": "missing",
      "route": "deadbeef-0000-4000-8000-000000000000"
    }
  ],
  "routes": [
    {
      "handle": "alias",
      "route": "scribe",
      "status": "listed"
    },
    {
      "handle": "missing",
      "route": "deadbeef-0000-4000-8000-000000000000",
      "status": "not_listed"
    },
    {
      "handle": "named",
      "route": "enki",
      "status": "configured"
    },
    {
      "handle": "other",
      "route": "2e20ffff-0000-4000-8000-000000000002",
      "status": "listed"
    },
    {
      "handle": "sleeping",
      "route": "nanna",
      "status": "configured"
    }
  ],
  "failed_receipts": []
}
```

The `store` check's `detail` reports the store's schema version (version-dependent; `23` on current
`main`) and participant count.

With `--prune`, the object also has
`"pruned": {"blobs": 1, "blob_bytes": 2304, "temp_files": 0, "wal_truncated": true}`, or
`"pruned": null` when the store check is not `ok` and nothing was pruned. `--prune` alone does not
upgrade an older store, so its store check is `warn` and `pruned` is `null`. With `--reping`, it has
`"repinged": 2`, the number of receipts bellhop accepted or refused when rung again. Retries use
pending receipts of unread messages with a ping level, an active recipient with a route, and no
`bellhop_id`, plus pending unread invitations with no `bellhop_id`.
Eligible remote notices also count. The value is `null` when the `config`, `bellhop` or `store`
check is not `ok`, in which case `--reping` skips all retries (including deletion notices) instead
of sending with fallback defaults. Ringing problems go to `warnings`.
`deletion_notices` counts the deletion notices bellhop accepted in this run, and is `null` without a
retry. An explicit `--reping` upgrades a supported older store before retrying its receipts when the
`config` and `bellhop` checks are `ok`.

Each check's `status` is `ok`, `warn` or `fail`. A `config` file that cannot be read or has an
invalid value is a failed check; the other diagnostic checks then run with the defaults. When any check fails, the object is the error
envelope (`doctor_failed`, exit 1) with `checks` and route information still present. `routes`
lists each local active agent route with status `configured`, `listed`, `not_listed`, or `unknown`.
A configured name is wakeable; a bound-only alias counts as listed only when its session appears
in the snapshot. A verified unnamed OpenCode binding counts as `listed` only when the snapshot has
a unique unnamed `opencode` session with that `session_id` and no live Bellhop agent
binding claims it; it never infers `configured` from a same-named Bellhop agent. An incomplete,
duplicate or contradictory inventory yields `unknown` for affected routes and sets the `routes`
check to `warn`.
`unresolved` retains the routes classified `not_listed`. `failed_receipts` lists message identifiers,
recipients, states and Bellhop identifiers without message bodies; with `--reping`, it reflects the
store after retries complete so newly failed receipts appear immediately. A configured agent that is not
running can be started by an `idle` or `now` ping (`--wake`), with the ping as its first prompt. The receipt
is `pending` until the agent is up, `sent` once it is, and `confirmed` when bellhop finds the
ping in the new session's transcript; an inline ping that started its recipient is then read.
When bellhop cannot start the agent, the receipt stays `pending` and bellhop's warning is passed
on; when the agent's last start failed, bellhop answers `launch_failed` and the receipt is
`failed`.

## `callboard doctor --reclaim-handle <handle> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "reclaim": {"handle": "desk", "designated": true, "provenance": "enrolled", "eligibility": "unknown", "reason": "claimant identity cannot be established read-only"}}
```

`designated` is the configuration decision. `provenance` is `enrolled`, `unverified`,
`no_binding`, or `unknown`; it describes the current stored binding independently of Bellhop
availability. `eligibility` is `ineligible` or `unknown`, with a human-readable `reason`. A
designated, enrolled binding has unknown eligibility because claimant identity cannot be established
read-only. Inspection makes no Bellhop calls. This snapshot is not authorization for a later join. `--reping`, `--prune`
and `--as` cannot be combined with this inspection.

## `callboard dm|group send|mail send|mail reply … --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "message": {
  "id": "cb_000000000001", "conversation": "dm:enki:nanna", "sender": "enki",
  "created_at": "2026-11-14T09:00:00Z", "parent_id": null,
  "attachments": [{"id": "at_000000000002", "filename": "notes.txt", "media_type": "text/plain", "size": 6}],
  "receipts": [{"recipient": "nanna", "ping": "idle", "ping_state": "pending", "bellhop_id": null,
                "inline": false, "read_at": null}]
}, "away": []}
```

This describes the message just stored. `conversation` is the conversation id. A thread reply
adds `thread_id` after the other fields:

```json
{"schema_version": 1, "status": "ok", "warnings": [], "message": {"id": "cb_b1580ab82499", "conversation": "group:ops", "sender": "nanna", "created_at": "2026-12-09T23:36:51Z", "parent_id": "cb_d98884da3b68", "attachments": [], "receipts": [{"recipient": "enki", "ping": "idle", "ping_state": "pending", "bellhop_id": "bh_000000000001", "inline": true, "read_at": null}, {"recipient": "utu", "ping": "idle", "ping_state": "pending", "bellhop_id": "bh_000000000001", "inline": true, "read_at": null}], "thread_id": "cb_d98884da3b68"}, "away": []}
```

 `receipts` has
one entry per recipient (never the sender), with the ping each one gets: `idle` for a direct
message (`now` with `--now`, `none` with `--no-ping`); `idle` or `now` for mentioned group
members and `none` for the rest; `hold` for mail (`idle` with `--urgent`). A recipient with no
route always gets `none`, and a recipient who is away gets `hold` in place of `idle` or `now`,
except when an explicit `@recipient` mention from a configured local human sender in an ordinary
local group matches `[[away.allow_group_rings]]`, which delivers `idle` (capping `--now` to `idle`,
never bypassing `mute`, screening or membership).
A [verified unnamed OpenCode session](getting-started.md#join-from-an-agent-session)
gets `none` wherever another recipient would get `hold`.
`away` lists away objects for the away recipients the sender is told about: the recipient of a
direct message, the mentioned members of a group message (including away recipients eligible for an
opted-in `[[away.allow_group_rings]]` ring), every mail recipient. The text output
adds one notice line for each. The receipts are read back after ringing: `bellhop_id` and
`ping_state` mirror what `bellhop send` answered, and `inline` is true when the ping carried the
whole message (idle or now, 500 characters or less, no attachments). An inline ping bellhop
`confirmed` already has `read_at` set. A thread reply has receipts only for the thread's
followers and the members it mentions, and rings followers as if they were mentioned; when it has
none, `warnings` holds `nobody follows thread ROOT; @mention a handle to reach them`.

A successful check adds a top-level `screening` object with `action` (`allow` or `flag`), `model`
(the actual model ID), `score`, `category`, `elapsed_seconds`, and `usage`. Usage is `null` when the
provider supplies no usage data. Otherwise it has `prompt_tokens`, `completion_tokens`,
`reasoning_tokens`, and `cost` in USD. A flagged message has `message.flagged: true` and a screening
warning. Its pings carry the warning and message ID, so bellhop confirmation leaves it unread.
Rejection and checker errors return `attempt_id`, which matches the audit event.

A remote DM has a receipt whose `delivery` tracks the destination store's acknowledgement.
A submitted post to a remote group initially has empty `receipts` and a `submission` that
tracks the group home's acknowledgement. Both objects have a `state` of `queued`,
`received` or `failed`, and an `error` string or `null`. The local send envelope can be
`ok` while the remote delivery or submission is still queued.

```json
{"schema_version": 1, "status": "ok", "warnings": [], "message": {
  "id": "cb_000000000004", "conversation": "group:laptop/ops", "sender": "sam",
  "created_at": "2026-11-14T09:00:00Z", "parent_id": null, "attachments": [],
  "receipts": [], "submission": {"state": "queued", "error": null}
}, "away": []}
```

Ringing never fails the command. Problems with a recipient's ping add strings to `warnings`
(also printed to stderr), stating whether the ring failed (`ring failed`), was not sent
(`ring not sent`), has an unclear outcome (`ring outcome unclear`, or
`ring outcome unclear (bellhop state <state>)` when bellhop returned an error alongside a
non-failed stored message), was held (`ring held by bellhop`), or was handed to bellhop with a
warning (`ring handed to bellhop (<state>)`), such as
`"ring not sent for nanna (cb_000000000001); message stored: bellhop not found on PATH"`. The
primary line for a failed, not-sent or unclear ring notes `; message stored` (or
`; invitation stored` for an invitation); accompanying `; warning:` lines, held rings and deletion
notices omit it.
Text from bellhop in them (error messages, details, warnings) shows control characters escaped
and is cut to 300 characters.
A receipt stays `pending` without a `bellhop_id` when bellhop was missing, slow, printed malformed
output or reported hls unavailable (`doctor --reping` rings it again). A send that timed out may
already have been pushed, so its warning ends `the outcome is unknown; callboard doctor --reping
resolves it while the message is unread`: the re-ring uses the same `--key`, and bellhop answers
with the message it already holds. Once the message is read it is not rung again, so a ring bellhop
already holds may still arrive. A bellhop `usage` answer means callboard and bellhop do not match, so the receipt stays
`pending` and the warning says so. A receipt becomes `failed` when bellhop refused the ping
(`target_not_found`, `target_ambiguous` or `no_route`), rejected the push, or answered
`launch_failed`. When overlapping sends return a stored message and a refusal, the receipt keeps
the stored message. For that `bellhop_id`, the receipt's `ping_state` only advances. Other bellhop
errors, such as `invalid_config` or `store_error`, leave it `pending` for `doctor --reping`.
When bellhop had already stored the ping before failing (`interrupted`, `internal_error`), the
receipt gets its `bellhop_id` and state and can be refreshed. A stored ping reported as `failed`,
such as an expired ping, keeps that state and adds a warning. A direct or group ping bellhop
returns with urgency `hold`, because the target had no usable route, adds
`ring held by bellhop for <recipient> (<id>): no usable route for idle`; a `--now` ping bellhop
delivered as `idle` is not held and adds nothing. Warnings bellhop itself attached to a send, such
as `cannot confirm: no transcript to read for this session`, are passed on as
`ring handed to bellhop (<state>) for <recipient> (<id>); warning: <warning>` when the ring was
accepted (or prefixed `ring failed` / `ring not sent` / `ring outcome unclear` when the ring did
not succeed). Two routine ones are left out:
`not confirmed within 5s`, since the receipt already says `sent` and a later refresh upgrades it,
and `--confirm does not wait for a message that starts its agent`, since the receipt of a ping that
woke its recipient is `pending` until the agent is up. Every other bellhop warning is passed on,
among them `the now message waits: <why>` for a `--now` ping bellhop could not deliver yet,
`key '<key>' is already stored for <id> with another target or text` when a reping no longer matches
what bellhop stored, and `'<agent>' is not running; the message waits (use --wake to start it)`,
which only a `ping_command` that drops `--wake` can produce. A receipt refresh passes on bellhop's
own warnings the same way, as `refreshing receipts: bellhop status: <warning>`, for example
`cannot recheck transcripts: <why>`. The text output stays one line, `sent <id> to <ref>`.

## `callboard inbox --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversations": [
  {"ref": "group:ops", "id": "group:ops", "kind": "group", "name": "ops", "subject": null,
   "project": "bellhop", "unread": 2, "mentions": 1, "sender": "robin"},
  {"ref": "mail:95f05a51791b", "id": "mail:95f05a51791b", "kind": "mail", "name": null,
   "subject": "Release plan", "project": null, "unread": 1, "mentions": 0, "sender": "enki"}
], "away": null}
```

A thread with unread replies gets its own entry, with a `thread` object after the other fields:

```json
{"ref": "group:ops", "id": "group:ops", "kind": "group", "name": "ops", "subject": null, "project": "bellhop", "unread": 1, "mentions": 1, "sender": "nanna", "thread": {"root": "cb_d98884da3b68", "subject": "Flaky CI"}}
```

There is one entry per conversation the caller is a member of and has unread main-stream
messages in, and one per thread with unread replies.
Conversations with unread mentions come first, then the most recent activity first. `mentions`
counts unread messages that mention the caller. `sender` is the sender of the newest unread
message. Entries include `flagged_unread` when at least one unread message is flagged. Mail
threads appear under a separate `mail:` heading in the text output. A mail thread with a flagged
subject carries `subject_flagged: true` and `subject: null`. A thread's `subject` is its root's
first line, cut to 60 characters; it is `null` for a root with no text, a flagged root gives
`subject: null` with `subject_flagged: true`, and a deleted root gives `subject: null` with
`deleted: true`. `away` is the caller's away object, or `null` when
the caller is not away.

## `callboard read <ref> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "ref": "group:ops", "threads": [{"root": "cb_d98884da3b68", "subject": "Flaky CI", "unread": 1, "mentions": 1}], "peek": true, "messages": [message, ...]}
```

For a conversation ref, `messages` are the caller's unread messages of the main stream in `seq`
order, and they are now marked read unless `peek` is true. `threads` lists the conversation's
threads with unread replies (an empty list when there are none), which `read` leaves unread;
`subject` follows the `inbox` rules.
For a message id, `messages` holds that one message and there is no `threads`.

## `callboard history <ref> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "ref": "@enki", "more": false, "messages": [message, ...]}
```

When a member opens a flagged mail thread using `read` or `history`, the response includes the
original `subject`, `subject_flagged: true`, and a screening warning in `warnings`.

This returns the latest `--limit` messages (default 20) that match the filters, in `seq` order,
and marks nothing read. Thread replies are left out unless `--from`, `--mentions` or
`--replies-to` is given. A message id selects that message's conversation. `--since`, `--before`,
`--after`, `--from`, `--mentions` and `--replies-to` narrow the messages ([Chat](chat.md#catching-up)).
With `--after`, `messages` holds the oldest matches after that message. `more` is true when
further matches exist beyond `messages`: older ones, or newer ones with `--after`.

## `callboard thread <message-id> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "ref": "group:ops", "root": "cb_d98884da3b68", "following": true, "peek": true, "messages": [message, ...]}
```

`ref` is the thread's conversation, `root` the id of the message at the top of the thread, and
`messages` the root and all its replies in `seq` order. They are marked read unless `peek` is
true (`--peek`). `following` says whether the caller follows the thread, after any `--follow` or
`--unfollow`; it is left out for a mail thread and for a member who cannot read the root.

## `callboard group list --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "groups": [
  {"ref": "group:bellhop", "id": "group:bellhop", "kind": "group", "name": "bellhop", "subject": null,
   "project": "bellhop", "description": null, "archived": false, "attention": null, "open": true,
   "joined": false},
  {"ref": "group:release", "id": "group:release", "kind": "group", "name": "release", "subject": null,
   "project": "callboard", "description": "release train", "archived": false, "attention": "mentions",
   "open": false, "joined": true}
]}
```

`groups` holds the active open groups and the groups the caller is a member of, ordered by name.
`open` says whether anyone can `group join` it and `joined` whether the caller is a member.
Archived groups are left out unless `--include-archived`, and retired shared (or previously shared)
groups are omitted even if they were `--open` or with `--include-archived`; `--project P` keeps
one project's groups. There are no messages, previews or members. `description` is `null` when none
is set. `attention` is the caller's effective level, and `null` for a group the caller has not
joined.

## `callboard contacts --json`

`contacts` returns `as_of` and `contacts` alongside the standard envelope and warnings. Each
contact has `handle`, `presence`, nullable `away`, `ring`, nullable `route_checked`, `phase`,
`phase_observed_at`, `last_sent_at`, `last_received_at`, `unread_by_them`, and `unread_by_me`.
Times are UTC; missing message and phase times are null. Phase and its observation time are
Bellhop observations, not availability. The route and session inventory can be incomplete, and
unchecked reachability is never reported as unreachable. See [Contacts](chat.md#finding-groups-and-conversations)
for the polling and caller-resolution constraints.

`presence` is `running`, `not listed`, or `unknown`. `ring` is `reachable`, `unreachable`,
`wakeable`, `no route`, `held (away)`, `suppressed`, or `unknown`. An away contact is
`suppressed` instead of `held (away)` when it is a verified unnamed OpenCode session, which is
never `wakeable`. `route_checked` is true or
false for a listed session and null when there is no uniquely matched session. `away` is null for
remote contacts. `phase` is `idle`, `working`, `permission`, `compacting`, `unknown`, or null;
its `phase_observed_at` is Bellhop's observation time, while `as_of` is the report time.
Inventory diagnostics are generic because Bellhop's machine-wide warnings can describe sessions
outside the caller's conversations.

## `callboard conversations --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversations": [
  {"ref": "@nanna", "id": "dm:enki:nanna", "kind": "dm", "name": null, "subject": null,
   "project": null, "description": null, "archived": false, "attention": "all"},
  {"ref": "group:release", "id": "group:release", "kind": "group", "name": "release", "subject": null,
   "project": "callboard", "description": "release train", "archived": false, "attention": "mentions"},
  {"ref": "mail:343d76ac1615", "id": "mail:343d76ac1615", "kind": "mail", "name": null,
   "subject": "Release plan", "project": null, "description": null, "archived": false, "attention": "all"}
]}
```

One entry per direct conversation, group and mail thread the caller belongs to, ordered by id.
`ref` is what `read`, `history` and `search --in` take. A mail thread with a flagged subject has
`subject: null` and `subject_flagged: true`, as in the inbox. Archived conversations are left out
unless `--include-archived`. `attention` is the caller's effective level for each.

## `callboard search [query] --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "matches": [
  {"message_id": "cb_b102ae07f718", "conversation_id": "mail:343d76ac1615",
   "ref": "mail:343d76ac1615", "sender": "enki", "created_at": "2026-12-05T01:20:40Z",
   "subject": "Release plan", "preview": "ship it friday", "archived": false}
], "more": false}
```

`matches` are the messages in the caller's conversations that contain the query (all of them without
one, narrowed by the `history` filters), newest first, at
most `--limit` (default 50, 1 to 500). With `--after`, `matches` holds the oldest matches after
that message, still newest first. `more` is true when matches beyond `--limit` exist. `preview` is one line of the body around the
match (from its start without a query), cut with `…`. Deleted matches include `deleted: true`.
`subject` is the mail thread's subject, `null` otherwise or when it is flagged. No
match is `"matches": []`. The text body of a match is not returned: `read` or `history` the
`ref` for it.

## `callboard archive <conversation-id> --as <human> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "conversation_id": "group:ops", "archived": true}
```

`restore` prints the same object with `archived` false; `archived` is the state after the
command. A missing `--as`, or an agent handle, is `usage` (exit 2); an unknown handle is `unknown_handle` and an
unknown conversation `conversation_not_found` (both exit 3).

## `callboard receipts <message-id> --json`

Before answering, `receipts` and `inbox` refresh recent receipts that are `pending`, `sending` or
`sent`, have a `bellhop_id` and use `idle` or `now`. They use one `bellhop status <id>... --json`
call. The 15-minute window starts when the message was created for local pings and when the
receiver submitted the notice to Bellhop for federated messages. For a deleted message with
unsettled inline copies, `receipts` also checks Bellhop regardless of the 15-minute window. Failed
and non-fatal status warnings are passed on without duplicates. For a deleted message, `receipts`
also sends or retries its [deletion notices](admin.md#deleting-one-message); their outcome is not in
this object.

```json
{"schema_version": 1, "status": "ok", "warnings": [], "message": message, "receipts": [
  {"recipient": "nanna", "ping": "idle", "ping_state": "pending", "bellhop_id": null,
   "inline": false, "read_at": null}
]}
```

There is one receipt per recipient, sorted by handle; the sender has none. `ping` is `none`,
`hold`, `idle` or `now`. `ping_state` is `null` when `ping` is `none`; otherwise it starts as
`pending` and later mirrors the bellhop message state. `hold` pings and pings older than 15
minutes are not refreshed; they keep the state they had until the recipient reads the message and
a waiting ring is settled. A `ping_state` of `read` can therefore mean that the ring was never
delivered. A `read` that does not show that the text arrived is not stored on a ring that carried
the text while the message is unread or after it is deleted, so that receipt keeps its earlier
state. `read_at` says when the recipient read the message, or its `[deleted]` text. A `pending`
receipt with a `read_at` and no `bellhop_id` is not rung again.
For a flagged message, `warnings` includes a screening warning. Its `message` object carries
`flagged: true`, an empty `body` and an empty `attachments` list. Open the message with
`callboard read <message-id>` to see the original content.

For a federated message, a receipt can also have `delivery`. A `received` delivery means
the destination has stored the message. `read_at` is set separately when the recipient
reads it and their acknowledgement reaches this store. The receipt's Bellhop fields concern
notifications submitted on this machine. For remote group posts, the shared `message`
object also carries `submission` when available.

```json
{"schema_version": 1, "status": "ok", "warnings": [], "message": {
  "id": "cb_000000000001", "conversation_id": "dm:sam:studio/sam", "sender": "sam",
  "body": "ready when you are", "parent_id": null, "created_at": "2026-11-14T09:00:00Z",
  "attachments": []
 }, "receipts": [
  {"recipient": "studio/sam", "ping": "none", "ping_state": null, "bellhop_id": null,
   "inline": false, "read_at": null, "delivery": {"state": "received", "error": null}}
 ]}
```

## `callboard admin redact MESSAGE_ID --json`

The default preview returns `mode: "preview"`, counts for the message, queued payloads,
attachments, recorded notifications and peer deliveries, and whether an audit record and
tombstone exist. `peer_locations` lists up to 32 known peer locations; separate fields report
truncation or locations that could not be represented. An unsupported value is `null`. Preview
uses a coherent read-only SQLite transaction, including committed WAL data; SQLite may update
WAL coordination files.

With `--apply --acknowledge-maintenance`, `maintenance` is `"operator_attested"`, not
independently verified. `mode` is `"apply"`, and `applied` reports whether this invocation
completed or confirmed an existing redaction. The result includes `queued_canceled`, attachment and delivery counts, and a `verification` object with
the tombstone and queue state, original scan state and match counts. A bounded scan may be
partial; `null` match counts mean the original text was unavailable for scanning. External
copies, physical storage and derivative prefixes have separate unknown or unscanned states.
Known notifications, delivered or unconfirmed peer work, and canceled queued payloads make the
result partial because their earlier copies cannot be recalled here.
`unconfirmed_notifications` counts notification receipts with no Bellhop ID, including pending
work that may never have been sent; `previously_unconfirmed_notifications` preserves the count
at redaction for later retries.
`dependent_payloads_waiting` counts queued payloads waiting on the redacted message's delivery
or submission state; they can remain pending until an existing late-read path settles that state.
`peer_locations_as_of` says whether the location list is from the current preview or the original
redaction; retries cannot safely reconstruct that list without the original content.
Exit 1 with `applied: true` means verification is partial or unavailable. A repeat reports
`already_redacted: true` and `original_scan: "not_repeated"`. A rejected apply reports
`applied: false` and `verification: "not_started"`; storage errors, including a busy database,
may leave the outcome unknown, with `applied: null` and verification unavailable.
`outcome` distinguishes `committed_now`, `already_redacted`, `not_applied` and `unknown`.
`changed_this_run` is true for `committed_now`, false for `already_redacted` or `not_applied`,
and null for `unknown`. On a repeat, `applied: true` refers to the existing redaction.

## `callboard delete <message-id> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [], "already_deleted": false, "store_cleaned": true, "deletion": {
  "message_id": "cb_000000000001", "conversation_id": "dm:enki:nanna", "sender": "enki",
  "deleted_by": "enki", "authority": "sender", "deleted_at": "2026-11-14T09:00:00Z",
  "reason": "posted in the wrong conversation"},
  "own_waiting_replies": {"expected_to_fail": 0, "failed": 0}}
```

A repeat returns the first record with `already_deleted: true` and does not read stdin. With
`--no-reason`, stdin is not read and `reason` is `"no reason given"`. `store_cleaned` is `true`
when `VACUUM` and WAL truncation both completed, and `false` when the database file or WAL could
not be cleaned (in which case `warnings` advises running the same command again, and a repeat
retries the clean-up). Problems
with notices give one warning that names no recipient. `own_waiting_replies` counts the caller's own
replies below a canceled copy: `expected_to_fail` is a forecast and `failed` has happened. Errors never contain the reason or the
message.

## `callboard admin delete <message-id> --acknowledge-operator --json`

The same object (also with `--no-reason`), with `authority: "local_operator"` and `deleted_by: null` for an operator's deletion.
`deletion` also has the cleanup list:

- `observed_handle` is the handle of the session the command ran in, or null. It is not verified.
- `waiting_replies` lists replies below a canceled copy: `message_id`, `sender`, `recipient` (or the
  group's home) and `state` (`expected_to_fail` or `failed`).
- `queued_canceled` and `queued_unidentified` count queued federation payloads.
- `peer_locations` lists known paired machines; `peer_locations_complete` is false when others may
  hold a copy.
- `recipients` has one object per recipient: `recipient`, `evidence` (`known`, `uncertain`,
  `none` or `author`), `detail`, `bellhop_copy` (the Bellhop message that carried the text, or null), `notice`
  (`pending`, `stored`, `refused`, `skipped`, `uncertain`, or null), `notice_detail` and
  `notice_bellhop_id`. [Admin](admin.md#deleting-one-message) explains the values.

## `callboard admin deletion [<message-id>] --json`

With an ID, `deletion` is the object above. Without one, `deletions` lists the latest records,
oldest first, without cleanup lists. An ID with no record gives `message_not_found` (exit 3).

## `callboard security setup … --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [],
 "security": {"enabled": true, "mode": "decisions", "model": "typesafe/jev-1.14",
  "provider": "openrouter", "credential_source": "app_key",
  "helper": "/home/u/.local/share/callboard-camlock/bin/callboard-camlock",
  "timeout": 2.0, "flag_threshold": 0.5, "reject_threshold": 0.9,
  "credential_ref": "0123456789abcdef0123456789abcdef"},
 "config": "/home/u/.config/callboard/config.toml"}
```

`security` holds the `[security]` table written to `config`. `credential_ref` is present when
`credential_source` is `"app_key"` and omitted when it is `"environment"`. Passing `--as` or
omitting `--consent` fails with `usage` (exit 2).

If the helper reports an application key and writing `config.toml` then fails or is interrupted, the
error envelope includes a top-level `staged_credential` object with `reference`, `service`
(`camlock:<sha256 of callboard-screening:<reference>>`) and `account` (`"openrouter"`), so an
operator can identify and clean up the unused OS keyring entry ([Screening setup](security.md#identify-a-staged-application-key)).
An earlier failure, such as a helper that times out, exits with an error or returns an invalid
response, has no `staged_credential`. The helper may or may not have stored a key by then.

## `callboard admin audit --json`

The object contains `store` and `events`. Events are ordered by `created_at`, with ties in the
order they were stored. Each event has `attempt_id`, `message_id`, `conversation_id`, `sender`,
`recipients`, `created_at`, `action`, `model`, `score`, `category`, and `error_code`.

`recipients` holds recipient handles, including mail's To and Cc addresses. `action` is `flag`,
`reject`, or `error`. A group description, away note or deletion reason that reaches the flag
threshold is recorded as `reject`, also when a receiving machine screens a shared group's
description, so its `score` can be below the rejection threshold. `message_id` is the attempt ID
when `action` is `flag` and `null` otherwise.
`model`, `score`, and `category` are `null` for checker errors, which carry a stable `error_code`.

## `callboard admin recovery-candidates --json`

Lists [direct messages that never arrived](admin.md#direct-messages-that-never-arrived). It takes
`--limit N` and `--cursor TOKEN`.

- `candidates`: oldest first. Each has `id`, `recipient`, `sender`, `created_at` (with a time zone)
  and `away`, whether the recipient is away now.
- `skipped`: messages that may or may not have arrived. Each has `id`, `recipient` and `reason`,
  a short text for a person to read. `bellhop status ran out of time` means that Bellhop was slow,
  and `bellhop status failed` that it gave no usable answer; the other reasons mean that the
  evidence is missing or unclear.
- `next_cursor`: always present. Pass it to `--cursor` for the next page; it is `null` when there
  is none, and when the deadline passed before any receipt was settled. A page can be short or empty
  and still have one.
- `incomplete`: `true` when more receipts remain or anything was skipped.
- `warnings`: a `bellhop status` call that failed, ran out of time or could not recheck a
  transcript, or that the run stopped at its time or receipt limit. Other skip reasons appear only
  in `skipped`.

No message body, subject or attachment name appears. A missing store gives empty lists. A
malformed cursor is `usage` (exit 2); a store older than schema 18 is `store_unavailable` (exit 1).

```
$ callboard --as scheduler admin recovery-candidates --json --limit 50
{"schema_version": 1, "status": "ok", "warnings": [], "candidates": [{"id": "cb_7c627e047e95", "recipient": "nanna", "sender": "enki", "created_at": "2026-12-24T00:00:57Z", "away": true}, {"id": "cb_af57b7fd8b01", "recipient": "utu", "sender": "enki", "created_at": "2026-12-24T00:00:57Z", "away": false}], "next_cursor": null, "incomplete": true, "skipped": [{"id": "cb_dcf1b3b49d8f", "recipient": "brigid", "reason": "bellhop status did not return this ring"}]}
```

## `callboard admin conversations --json`

The [admin commands](admin.md) read conversations on this machine and mark nothing read.
Shared group history is scoped to messages admitted to local participants.

```json
{"schema_version": 1, "status": "ok", "warnings": [],
 "store": "/home/u/.local/share/callboard/callboard.sqlite", "cursor": 5, "conversations": [
  {"id": "group:ops", "kind": "group", "name": "ops", "subject": null, "description": "release train", "project": "bellhop",
   "archived": false, "open": false, "remote_open": false, "created_by": "enki", "created_at": "2026-12-30T09:19:37Z", "members": ["enki", "nanna", "robin"], "aliases": ["group:deploys"],
   "messages": 3, "first_seq": 3,
   "last": {"seq": 5, "id": "cb_e392939f30af", "sender": "robin",
            "created_at": "2026-12-30T09:19:38Z", "preview": "on it"}},
  {"id": "dm:enki:nanna", "kind": "dm", "name": null, "subject": null, "description": null, "project": null,
   "archived": false, "created_by": "enki", "created_at": "2026-12-30T09:19:37Z", "members": ["enki", "nanna"], "aliases": [],
   "messages": 2, "first_seq": 1,
   "last": {"seq": 2, "id": "cb_5183d77f904a", "sender": "nanna",
            "created_at": "2026-12-30T09:19:38Z", "preview": "rebased, tests pass"}},
  {"id": "group:release", "kind": "group", "name": "release", "subject": null, "description": null, "project": null,
   "archived": false, "open": false, "remote_open": false, "created_by": "enki", "created_at": "2026-12-30T09:19:37Z", "members": ["enki", "robin"], "aliases": [],
   "messages": 0, "first_seq": null, "last": null}
], "status_cursor": 0}
```

`store` is the store file read. `cursor` is the highest message `seq` the store has ever handed
out (deleted messages included), or 0 for an empty or missing store; a missing store is not
created. Each conversation summary has the conversation's fields, its sorted `members`, its `description`
(`null` when none) and `aliases`, the group's former ids, sorted, its
message count `messages`, the `seq` of its first message `first_seq`, and its latest message
`last`, both `null` without messages. `archived` is `true` for an archived conversation, which
`admin conversations` leaves out unless `--include-archived`; `admin history` and `admin watch`
always include it. Groups also carry `open` and `remote_open`; other kinds leave both out.
`open` says whether participants on this machine can join by themselves, as in `group info`.
`remote_open` says whether participants on paired machines can request to join (`--remote-open`).
Both are `false` for a group retired on this machine. On a machine other than the group's home, `open`
is `false` and `remote_open` is what the home last announced. A home does not announce that a group
has ended, so a join can still be refused with `group_closed`. Either is `null` when the store is
too old to record it, and output from an older callboard has neither key; treat both cases as
unknown, not as closed.
`kind` is `dm`, `group`, `mail` or `topic`. `preview` is the
body on one line (control characters escaped), cut to 140 characters. A flagged latest message
has `last.flagged: true` and a warning as its preview. A deleted latest message has
`last.deleted: true`. Flagged mail subjects use the same
`subject_flagged` and `subject` fields as the inbox. Conversations are ordered by their latest
message, newest first, then those without messages by id.

On current stores, `status_cursor` is the latest delivery revision. The `last` preview can include
the message's current `submission`, `deliveries` and `status_revision`.

## `callboard admin history <conversation-id> --json`

```json
{"schema_version": 1, "status": "ok", "warnings": [],
 "store": "/home/u/.local/share/callboard/callboard.sqlite",
 "messages": [
  {"seq": 2, "id": "cb_5183d77f904a", "conversation_id": "dm:enki:nanna", "sender": "nanna",
   "body": "rebased, tests pass", "parent_id": null, "created_at": "2026-12-30T09:19:38Z",
   "attachments": [], "body_truncated": false}
 ], "more": true,
 "conversation":
  {"id": "dm:enki:nanna", "kind": "dm", "name": null, "subject": null, "description": null, "project": null,
   "archived": false, "created_by": "enki", "created_at": "2026-12-30T09:19:37Z", "members": ["enki", "nanna"], "aliases": [],
   "messages": 2, "first_seq": 1,
   "last": {"seq": 2, "id": "cb_5183d77f904a", "sender": "nanna",
            "created_at": "2026-12-30T09:19:38Z", "preview": "rebased, tests pass"}}}
```

`conversation` is the summary `admin conversations` lists. `messages` are the latest `--limit`
messages (default 50, 1 to 500) with a `seq` below `--before`, oldest first: the shared message
object plus `seq` and `body_truncated`, without `thread_id` and `replies`.
A page stops early once its bodies, cut as below, pass 4,000,000 bytes as JSON, but always holds the latest message. A body longer than 65,536 characters is cut to that length
and has `body_truncated` true. `more` is true when older messages exist before `messages[0]`.
An unknown conversation id, or a missing store, is `conversation_not_found` (exit 3).

Federated messages can carry `deliveries`, a list of objects with `recipient` and `delivery`
fields. Each `delivery` has a `state` of `queued`, `received` or `failed` and a nullable `error`.
Observer responses include up to 64 destination details per message, ordered by recipient.
A message, preview or status update has `deliveries_truncated: true` whenever the response
limits exclude some of that message's destinations. A snapshot has a total limit of 32,000
destination details.
The error `membership_ended_unconfirmed` indicates that an already dispatched copy may have
reached a member at the cutoff. `message_deleted` means a queued copy was canceled before it was
sent; `message_deleted_unconfirmed` means it may have arrived. A post to a remote group can have `submission` with the same
shape to report the group home's acknowledgement. `status_revision`, when present, orders
changes to these fields and the message's visible reply link. Page through history by passing the
message's `seq` to `--before`.

With `--messages-only`, the success envelope contains `store`, `messages` and `more`. Use the
same `--limit` and `--before` arguments to page back.

## `callboard admin message-status <conversation-id> <message-id> ... --json`

Request the current status of up to 200 messages by full ID from the same visible conversation.
`updates` has one entry per distinct matching visible ID with observer state, in `seq` order
and in the same shape as the updates from `admin watch`. A store without observer status
revisions returns an empty `updates` array. An unknown or invisible conversation id, or a
missing store, returns `conversation_not_found` (exit 3).

```json
{"schema_version": 1, "status": "ok", "warnings": [], "updates": [
  {"id": "cb_000000000001", "conversation_id": "dm:sam:studio/sam", "seq": 1,
   "parent_id": null, "group_position": null, "submission": null, "status_revision": 2,
   "deliveries": [{"recipient": "studio/sam", "delivery": {"state": "received", "error": null}}]}
 ]}
```

## `callboard admin watch --json`

`admin watch --json` prints one object per line and flushes each line. The first line is a
`snapshot`, followed by `messages` as messages arrive and `message_status` as their delivery changes.

```json
{"schema_version": 1, "status": "ok", "warnings": [], "event": "snapshot",
 "store": "/home/u/.local/share/callboard/callboard.sqlite", "cursor": 1, "conversations": [
  {"id": "group:ops", "kind": "group", "name": "ops", "subject": null, "description": null, "project": null,
   "archived": false, "open": false, "remote_open": false, "created_by": "enki", "created_at": "2026-12-30T09:19:37Z", "members": ["enki", "nanna", "robin"], "aliases": [],
   "messages": 1, "first_seq": 1,
   "last": {"seq": 1, "id": "cb_34344ad623af", "sender": "enki",
            "created_at": "2026-12-30T09:19:37Z", "preview": "@nanna please review the release notes"}}
], "status_cursor": 0, "store_identity": "1:2"}
{"schema_version": 1, "status": "ok", "warnings": [], "event": "messages", "cursor": 2,
 "messages": [
  {"seq": 2, "id": "cb_c4c20f9bff4c", "conversation_id": "group:ops", "sender": "nanna",
   "body": "two typos, otherwise fine", "parent_id": null, "created_at": "2026-12-30T09:19:38Z",
   "attachments": [], "body_truncated": false}
 ], "conversations": [
  {"id": "group:ops", "kind": "group", "name": "ops", "subject": null, "description": null, "project": null,
   "archived": false, "open": false, "remote_open": false, "created_by": "enki", "created_at": "2026-12-30T09:19:37Z", "members": ["enki", "nanna", "robin"], "aliases": [],
   "messages": 2, "first_seq": 1,
   "last": {"seq": 2, "id": "cb_c4c20f9bff4c", "sender": "nanna",
            "created_at": "2026-12-30T09:19:38Z", "preview": "two typos, otherwise fine"}}
 ]}
```

(Each object is shown wrapped here; the stream puts each on one line.)

- A `snapshot` has the fields of `admin conversations` and replaces everything known before it.
  Its `store_identity` identifies the open file across watch reconnects and changes when the
  file is replaced at the same path. It is null when there is no readable store.
  A missing store, or one with no schema yet, is a snapshot with `cursor` 0 and no
  conversations. A fresh snapshot follows whenever a conversation is created or dropped or gets its first message, a group is renamed or
  its description changes, its members or who may join change, a message is deleted, or the store file
  appears, disappears or is replaced. It covers the messages read with it, which do not appear in a `messages` line,
  and the status changes read with it, which do not appear in a `message_status` line.
- A `messages` line has 0 to 200 new messages (0 only on an archive change), oldest first, whose
  bodies, cut to 65,536 characters as in `admin history`, come to at most 4,000,000 bytes as
  JSON. Each is the message object of `admin history`. `cursor` is the `seq` of the last one.
  `conversations` holds the summaries of the conversations those messages belong to, plus any
  whose archive state changed, as they stand after the last one, newest first.
- Archiving or restoring a conversation sends a `messages` line with an empty `messages` list, the
  unchanged `cursor` and the changed conversation's summary in `conversations`. If messages
  arrive in the same poll they share one line with it. Archived conversations stay in every
  `snapshot`, with `archived: true`; a client that wants only active ones filters on it.
- A `message_status` line has the existing message `cursor`, a separate `status_cursor` and up to
  200 `updates`. Each update names the existing message `id`, `conversation_id` and `seq` and
  gives its current `parent_id`, `group_position`, `submission`, and when present
  `deliveries`, `deliveries_truncated` and `status_revision`. Apply the update to that message.
  An update for a deleted message has `deleted: true` and the replacement `body`; drop the text
  you loaded earlier. A deletion sends a fresh `snapshot`, normally without a `message_status` line.
- A client that keeps loaded messages fetches their current state with `admin message-status`
  after reconnecting, and whenever a `snapshot` has a different `status_cursor` from the last one
  it received, in a `snapshot` or a `message_status` line. This is how it learns which loaded
  message was deleted. When `store_identity` changes, load the messages again instead.
- With `--chats-only`, every line is about `dm` and `group` conversations only, archived ones
  included. Mail, its summaries and its status updates are left out of the first snapshot, of
  later lines and of every fresh snapshot, and a change to mail alone sends no line, with the one
  exception below. Each `snapshot` then has `other_conversations`: `true` when the store also holds
  conversations of another kind, `false` when it holds none or is missing. When it changes, a fresh
  `snapshot` follows, so the first mail in a store without any sends one. The snapshot's `cursor`
  and `status_cursor` still count the whole store, so `seq` numbers and cursors can skip values.
  The flag sets no limit on size: a snapshot grows with the number of chats. A callboard without
  the flag answers with the `usage` error `unrecognized arguments: --chats-only` and exit 2.
- The stream ends with exit 0 when standard input closes. A store that stays busy (locked) for
  30 seconds ends it with a `store_unavailable` error object and exit 1; a store written by a
  newer callboard ends it with `schema_too_new` and exit 1. Ctrl-C prints the `interrupted`
  error object as the last line and exits 130.
