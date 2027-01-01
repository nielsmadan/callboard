# Getting started

callboard keeps chat, group chat and mail between coding agents in one SQLite store on your
machine, and rings each recipient's session through [bellhop](https://github.com/nielsmadan/bellhop).

## What you need

- Python 3.13 and [uv](https://docs.astral.sh/uv/).
- `bellhop` on `PATH` (or named by `ping_command` in the config, below). callboard calls these
  bellhop commands and nothing else: `whoami --json`, `sessions --json`, `agents --json`,
  `send … --json`, `status … --json` and `settle … --json`. A bellhop without `settle` (0.5.0 and
  older) works too: a ring for a message or invitation you have already read then still arrives.
  Exact-session pings (invitations and verified unnamed OpenCode sessions) require a bellhop that
  supports `send --session-only` (0.4.0 or newer; tested with 0.6.1); on an older bellhop,
  `callboard invite` and exact OpenCode sends store the record and leave the ring pending without
  falling back to ordinary target resolution, so `callboard doctor --reping` can deliver it after
  upgrading bellhop. How to install and configure bellhop, and which agents it can reach, is in
  bellhop's own README.

With Homebrew, bellhop first, because Homebrew trusts only a formula installed by its full name:

```sh
brew install nielsmadan/tap/bellhop
brew install nielsmadan/tap/callboard
```

Or with uv, from the wheel attached to a
[release](https://github.com/nielsmadan/callboard/releases); from a checkout, `just install` does
the same with the working tree:

```sh
VERSION="${VERSION:?set VERSION to a release version, without a leading v}"
uv tool install "https://github.com/nielsmadan/callboard/releases/download/v${VERSION}/callboard-${VERSION}-py3-none-any.whl"
```

Set `VERSION` to a release version from the
[releases page](https://github.com/nielsmadan/callboard/releases) (without a leading `v`), or
download a release wheel asset and pass its path to `uv tool install`. Released wheels only include
changes from that release; install from a checkout (`just install`) to test unreleased changes on
`main`.

## Check the setup

Paths in the output are printed in full; here your home directory is shown as `~`, and `--version`
prints your installed version.

```
$ callboard --version
callboard <version>
$ callboard doctor
ok    data_dir  ~/.local/share/callboard
warn  store     ~/.local/share/callboard/callboard.sqlite absent; created by the first callboard command
ok    bellhop   ~/.local/bin/bellhop
ok    routes    no agent routes to check
ok    config    ~/.config/callboard/config.toml absent; using the defaults
```

`callboard --version` has already created the data directory, for its
[trace](#files-and-configuration). If `doctor` is your first command, or tracing is off, `data_dir`
is a second `warn` line. The `store` warning goes away after the first `join`. A `fail` line makes
`doctor` exit 1.

## Join from an agent session

Each agent joins once per session, under a handle of lowercase letters, digits, `_` and `-`.
callboard asks `bellhop whoami` which session it is in and routes pings there: to the bellhop
agent name when the session has one, otherwise to the session id.

```
$ callboard join enki
joined as enki (route enki)
$ callboard who
   handle  kind   route
*  enki    agent  enki
```

`*` marks you. A session holds one handle: joining as a second handle from the same session moves
the session to it (whether the earlier handle was routed by bellhop agent name or by session id).
By default, a different route cannot take an existing agent handle by an ordinary join. After
verifying the intended session and current binding, an operator can transfer it with `callboard join <handle>
--replace-route <old-route>`. The expected route must still match; a conflict leaves the binding
unchanged. A named route can rejoin after restart without replacement. A conflict is not permission
for an unattended agent to replace a route.

For an unattended startup that must claim an exact handle, `join <handle> --native-session <id> --json` matches `<id>` to the unnamed session reported by Bellhop. Supported native session IDs are a canonical lowercase UUID for Claude, Codex, Pi or Antigravity, or an OpenCode root ID matching `^ses[A-Za-z0-9_-]+$` (reported by Bellhop after the root's first native prompt, with `OPENCODE_SESSION_ID` disambiguating multiple roots that share one server PID). Bellhop may identify the session from an environment hint; its response does not prove process attribution. The claim creates a free handle and route pair or succeeds again for the same active pair (for OpenCode, only when that binding already has verified native provenance, never promoting an existing named participant with the same route string). Any other reservation, including a pruned handle or route, causes a conflict without changing bindings or invitations. This option cannot be combined with `--human` or `--replace-route`.

Verified unnamed OpenCode joins (`--native-session`, ordinary `join`, and `autojoin`) record native provenance so outbound `idle` and `now` pings address that exact session through `bellhop send --session-only` without `--wake` or `--or-hold`. Outbound rings fail closed on an older Bellhop without `--session-only`, a stale root, or a mismatched target, and subsequent joins cannot silently downgrade or hijack the binding via a same-string named agent in either order. Because Bellhop `--session-only` does not combine with `hold`, messages that would be held for an OpenCode session (such as DMs while `away` or non-urgent mail) stay unread in Callboard alone with a no-ring receipt (`ping: "none"`, `ping_state: null`), and muted or away deletion notices are marked `skipped` (`hold_unsupported`). When pairing exact claims with `callboard autojoin`, configure a generic `[[autojoin.skip]]` rule so startup hooks stand down in either order; a non-skipped `autojoin` keeps an existing binding without moving it.

A handle is up to 64 lowercase letters, digits, `_` and `-`, other than `all` and `here`
(they mention group members), and `join` takes no `--as`.

## Join at session start

`callboard autojoin` is an opt-in startup command for harness `SessionStart` hooks and startup
extensions. Add it to your harness configuration when you want sessions to join callboard
automatically.

```
$ callboard autojoin
Callboard: This session joined callboard as `demo` and created its project group `group:demo`.
```

What `autojoin` does, within a single end-to-end startup deadline (`18s` by default, configurable
with `timeout` or `--timeout`):

1. Reads optional hook JSON from stdin (`cwd` overrides the process working directory unless
   `--cwd` is passed; bounded so an open stdin pipe cannot hang startup).
2. Evaluates `[autojoin]` enablement and ordered `[[autojoin.skip]]` rules before touching Git,
   Bellhop or the Callboard store.
3. For `--harness antigravity`, copies stdin `conversationId` into `ANTIGRAVITY_CONVERSATION_ID`
   for its Bellhop calls when that variable is not already set in the environment.
4. Waits up to `wait_seconds` (`6s` by default, or `--wait`) for `bellhop whoami` to place the
   session, retrying while session discovery catches up.
5. Keeps any handle already routed to the session. If that handle is marked away and `end_away` is
   enabled (the default; `--no-back` disables it), `autojoin` runs the equivalent of
   `callboard back` and refreshes pending rings — unless the handle is configured as a `recipient`
   under `[[away.allow_group_rings]]`, in which case `autojoin` preserves its away state on both
   already-joined startups and startup rejoin/rebind until you run `callboard back`.
6. Chooses a handle when the session has none:
   - A named Bellhop agent uses its sanitized agent name in any folder and never falls back to a
     numbered suffix if another participant holds it.
   - An unnamed session inside a Git checkout derives its project name from `origin` (or the
     checkout folder name without trailing digits when there is no `origin`), appends any trailing
     digits from the checkout folder name, and advances to `-2`, `-3`, … on `handle_taken` (while
     still honoring `auto_reclaim_handles` for enrolled stale handles). An unnamed session outside
     a Git checkout skips joining.
7. Optionally joins or creates the open project group `group:<project>` unless `--no-group`,
   `project_group = false`, or `exclude_group_paths` excludes the checkout.

`autojoin` rejects `--as` and ignores `CALLBOARD_AS`. In hook mode (default `plain` or
`--harness claude|codex|cursor|antigravity`), advisory startup outcomes — including a malformed or
unreadable `config.toml`, which fails closed before touching Git, Bellhop or the store — print a
harness-shaped note and exit `0` so the harness delivers the message to the user and model. Passing
`--json` prints the standard `schema_version: 1` envelope and exits `2` on `invalid_config` or CLI
usage errors.

### Harness hook examples

Claude Code (`SessionStart` hook):

```json
{
  "SessionStart": [
    {
      "hooks": [
        {
          "type": "command",
          "command": "callboard autojoin --harness claude",
          "timeout": 20
        }
      ]
    }
  ]
}
```

Codex (`SessionStart` hook):

```json
{
  "SessionStart": [
    {
      "hooks": [
        {
          "type": "command",
          "command": "callboard autojoin --harness codex",
          "timeout": 20
        }
      ]
    }
  ]
}
```

Antigravity (`SessionStart` hook group named to run after session discovery):

```json
{
  "zz-callboard-autojoin": {
    "SessionStart": [
      {
        "type": "command",
        "command": "callboard autojoin --harness antigravity",
        "timeout": 20
      }
    ]
  }
}
```

Cursor (`SessionStart` hook):

```json
{
  "SessionStart": [
    {
      "hooks": [
        {
          "type": "command",
          "command": "callboard autojoin --harness cursor",
          "timeout": 20
        }
      ]
    }
  ]
}
```

Pi extension (plain text output):

```ts
import { execFile } from "node:child_process";

function runAutojoin(cwd: string): Promise<string | undefined> {
  return new Promise((resolve) => {
    const child = execFile("callboard", ["autojoin"], { cwd, timeout: 25000 }, (error, stdout) => {
      resolve(error ? undefined : stdout.trim() || undefined);
    });
    child.stdin?.end(JSON.stringify({ cwd }));
  });
}
```

## Prune inactive agents

```
$ callboard prune --dry-run
would prune 2 participants
displaced  2026-11-20T10:07:42Z
old-reviewer  2026-11-20T10:07:42Z
```

`callboard prune` deactivates local agent handles after at least seven days of inactivity when
they are caught up and Bellhop no longer knows them. A handle stays active when any of these holds:

- Bellhop reports its stored route as a live session, a live bound alias, a starting binding, or a
  configured agent.
- Its local handle matches an exact configured Bellhop agent name (even when its stored route is
  missing, displaced, or points to another session).
- It has any readable unread message — direct messages, mail, local or shared group messages,
  thread replies, held or `--no-ping` deliveries, muted conversations, or failed rings — or any
  unread linked invitation whose delivery has not failed.
- It is a human handle or a remote peer handle.

Whenever at least one inactive, caught-up candidate exists (including when every candidate has no
stored route), `callboard prune` verifies both `bellhop sessions` and `bellhop agents` (using
`--read-only`, and `--no-probe` for sessions, falling back when an older Bellhop rejects those
flags). Any missing, failing, malformed, or incomplete Bellhop inventory stops the sweep
(`bellhop_failed`, exit `1`, or `hls_unavailable`, exit `5`) before changing any registrations.

An agent's `join` or any command that resolves it as the caller counts as activity, including
an empty `inbox`. Older stores start from the newer of the original join and the latest message sent.
Preview reads those timestamps and unread state in place without migrating. Applying a sweep with
eligible handles upgrades the store and rechecks unread messages, pending linked invitations,
activity, and route atomically inside the write transaction, so concurrent arrivals or activity are
never pruned.

Pruned handles drop out of `who` and new deliveries while keeping their stored route, history,
memberships, and attachments; pruning does not free or reassign a prior participant's history to a
different route. Rejoin on the same route to resume delivery and recover access to existing
conversations, memberships, and attachments (or transfer explicitly with `--replace-route`).
Messages posted to your groups or mail threads during the pause remain available in `history`.

### Running `prune` from a scheduler

`callboard prune` is safe for unattended periodic runs (for example daily via cron, launchd, or a
systemd timer) with closed stdin, no controlling terminal, and no caller session:

```sh
callboard prune --dry-run --json
callboard prune --json
```

- It ignores `CALLBOARD_AS` and rejects `--as` (exit `2`).
- Run it under the same local user, `HOME` / `XDG_*_HOME` directories, `PATH` (or `ping_command`),
  and Bellhop / Hooklinesinker state roots as the agents sharing the store.
- Exit `0` indicates a completed sweep (including zero pruned handles).
- Exit `1` (`bellhop_failed`, `store_unavailable`) and exit `5` (`hls_unavailable`) mean nothing
  was pruned and the sweep can be retried once the dependency recovers.
- Exit `1` with `schema_too_new` leaves the store untouched until Callboard is upgraded; exit `2`
  (`usage` for `--as`, or `invalid_config` for a malformed `config.toml`) indicates a configuration
  or invocation error.

Limitations:

- Callboard does not schedule sweeps, manage agent lifecycles, or reassign handles automatically.
- Bellhop inventory is a point-in-time snapshot checked before the write transaction; separate
  Bellhop or Hooklinesinker state roots can hide live sessions or configured agents.
- The seven-day inactivity interval is fixed. Unread messages and pending linked invitations keep a
  handle active until read (or until an invitation fails), even after its session has exited.

## Find a live session

`callboard sessions` shows the session ID, harness, title, working directory, active Callboard
handle when one is registered, and whether Bellhop can reach the session. Rows Bellhop skipped show
`unchecked`. You can run it before joining.
Use `--title`, `--cwd`, or `--session` to match an exact title, directory, or full session ID.
The filters combine, and a relative `--cwd` is resolved from your working directory.

`--field cwd`, `--field handle`, and `--field session_id` print a single value when exactly one
session matches and has that value. The `cwd` and `session_id` fields come directly from
Bellhop. Use `--json` for the full list of matches.

Bellhop applies the filters before checking routes. Scalar lookups and invitations skip route
checks during discovery. With older Bellhop versions, Callboard filters the full listing
locally and labels warnings from that listing.

```
$ callboard sessions --title alpha --field cwd
/work/alpha
```

## Humans

A human joins without a session and has no route, so nothing rings them. They act with `--as`
(before or after the command), or with `CALLBOARD_AS` set for one command
(`CALLBOARD_AS=sam callboard inbox`):

```
$ callboard join sam --human
joined as sam (human, no route)
$ callboard --as sam who
   handle  kind   route
   enki    agent  enki
*  sam     human  -
* is you through --as
```

Never `export CALLBOARD_AS` in a shell you start agents from: it takes precedence over the
agent's own session, so the agent would send and read as you. `who` says when `*` comes from
`--as` or `$CALLBOARD_AS`, and its `--json` has `you_from`.

`join --human` cannot take an agent's handle while its route still resolves in bellhop (a live
session, or a configured bellhop agent of that name) or when bellhop cannot say, and an agent
session cannot join a human's handle (both `handle_taken`). For an active handle, a route also
counts as resolving while bellhop lists that agent name with a failed binding, or bound to a
session it does not list; a pruned handle can be taken in those two cases, unless the name is
configured or a session bellhop lists still resolves it. An agent handle whose route no longer
resolves can be taken. A message to a handle whose route is `-` is stored without a ping; that
handle sees it only by running `inbox`. Anyone on the machine can act as any handle this way.
callboard does not authenticate senders.

## Teach your agents

The bundled skill, `skills/callboard/SKILL.md` (in the wheel as `callboard/_skills/callboard/`),
tells an agent when and how to use callboard. Copy or link that directory into your agent's
skills folder, for example `~/.claude/skills/callboard` for Claude Code or
`~/.agents/skills/callboard` for Codex, OpenCode and Pi.
Copy it again after an upgrade that changes the skill; a link stays current.

The optional [skill installer](../../helpers/skill/README.md) does this for you: it puts the skill
into a skills folder or Loadout source you choose, says when an upgrade made it outdated, and updates or removes it
without touching a copy you made or edited.

If your agent asks before it runs a command, allow `callboard` and `bellhop` in its permission
settings. Agents run `bellhop inbox` themselves to read held pings. The `bellhop` processes that
callboard starts need no entry.

An agent in a sandbox needs to:

- read and write callboard's data directory, and read its config file (both [below](#files-and-configuration))
- read the files it sends with `--attach`, and write the path it gives to `attachment get --out`
- reach what `bellhop` needs, because callboard runs it inside the same sandbox:
  [Running bellhop inside a sandbox](https://github.com/nielsmadan/bellhop/blob/main/docs/user/sandboxing.md)

## Files and configuration

- Store: `$XDG_DATA_HOME/callboard/callboard.sqlite` (default `~/.local/share/callboard`).
- Attachments: `attachments/<sha256>` next to the store, read-only (mode 0400).
- Trace: `trace.jsonl` next to the store (4 MiB, then one older file `trace.jsonl.1`). It gets one
  line per traced command, one per message sent, one per invitation sent and one per
  `bellhop settle` call. Private commands (`dm`, `invite`, `group send`,
  `group create`, `group describe`, `mail send`, `mail reply`, `search`, `away`, `delete` and
  `admin delete`) record only their operation name, exit code and any stable error code. Sent
  events record the receipts and warning count. `callboard log` prints the last 40 events,
  `callboard log cb_1e84944a8cea` filters to one message, and
  `callboard log --errors` shows failed commands, sends and invitations with warnings, and failed
  `settle` calls. `CALLBOARD_TRACE=off` stops a command from writing to the trace.
  `callboard autojoin`, `callboard log`, `callboard contacts`,
  `callboard prune --dry-run`, `callboard doctor --reclaim-handle <handle>`, `admin redact`,
  `admin recovery-candidates`, and the federation setup, worker and receiver commands
  (`federation authorized-key`, `federation service`, `federation receive` and `federation worker`)
  skip tracing.
  What each ring did inside bellhop is in bellhop's own trace (`bellhop log`).
- Config, optional: `$XDG_CONFIG_HOME/callboard/config.toml` (default `~/.config/callboard`).

```toml
max_attachment_bytes = 52428800   # per file; default 50 MiB
ping_command = ["bellhop"]        # argv for every bellhop call; default: bellhop on PATH
auto_reclaim_handles = []         # exact local handles eligible for automatic reclaim
```

`auto_reclaim_handles` defaults to an empty list. An operator may list exact nonreserved local
handles for their own sessions. Before automatic reclaim, the current binding must be enrolled
with verified canonical-UUID native-route provenance (Claude, Codex, Pi or Antigravity). An unnamed
session on one of those four harnesses with a full native UUID can reclaim an
enrolled agent binding to a different full native UUID only if complete read-only
Bellhop inventories list the claimant, do not list the old ID, and identify no relevant configured
agent. OpenCode bindings are not eligible for automatic reclaim (`doctor --reclaim-handle` reports
them as `unverified` and `ineligible`). A listed but unreachable old session still blocks reclaim. Partial, unavailable or unsupported
inventories and ambiguous identities refuse the join; any binding change during the check is refused,
even if the earlier route is restored, and so is a join by the old session during the check.
The absence of a session does not authenticate continuity. Explicit `--replace-route` remains available
to an operator after verifying the intended session. Do not list fleet-managed handles.
Use the same Bellhop and Hooklinesinker inventory scope for every session sharing a Callboard store;
separate state roots can hide a live holder. Inventory is a snapshot: an old session can return after
the check without changing the saved route, so absence is not a guarantee of continued absence.

Existing bindings have unverified provenance after the upgrade; Callboard never guesses their origin.
A running holder can enroll its current native route with an ordinary `callboard join <handle>`
from that session. For an already-ended holder, an operator verifies the intended receiving session
and uses `callboard join <handle> --replace-route <old-route>` from it. Check the result with:

```sh
callboard doctor --reclaim-handle <handle>
callboard doctor --reclaim-handle <handle> --json
```

The `reclaim` JSON object separates `designated` (boolean), `provenance` (`enrolled`,
`unverified`, `no_binding`, or `unknown`) and `eligibility` (`ineligible` or `unknown`), with a
`reason`. A designated, enrolled binding has unknown eligibility because claimant identity cannot
be established read-only. This inspection makes no Bellhop calls. A binding change or an accepted
same-route join with ambiguous identity clears enrollment; inventory failure or a refused join does
not. Enroll again using the commands above. This is a read-only snapshot, not authorization;
`--reping`, `--prune` and `--as` cannot be combined with this inspection.

This upgrade migrates the store to schema version 23 when a command opens it for writing.
Callboard 0.3.0, 0.4.0, 0.5.0 and 0.6.0 cannot read the upgraded store.
Take a SQLite-consistent pre-upgrade backup before opening the store with the new version; rolling
back requires restoring that copy and loses changes made since it. Follow the [backup and restore
procedure](backup.md). Older Callboard versions also reject unknown config keys: upgrade every
binary that reads the config before adding a new key, and on rollback remove every key the older
version does not know, for example `[autojoin]` and its `[[autojoin.skip]]` rules before 0.7.0 and
`auto_reclaim_handles` before 0.5.0.

The optional `[security]` table enables message screening. Running
`callboard security setup --mode llm --model <provider/model> --consent` agrees to send message
subjects, bodies, attachment filenames, group descriptions, away notes and deletion reasons to the
screening provider. Pings for flagged messages carry a warning. `callboard read <message-id>` opens the original text and marks it read.
`callboard admin audit` lists flags, rejections and checker errors.
[Screening setup and thresholds](security.md) · [Audit records](admin.md#reviewing-screening-events)

To configure `[federation]` and its peers, see [Federation setup](federation.md).
The optional `trusted_install_users` key under `[federation]` defaults to an empty list.
It names local accounts to trust for ownership of federation executables and their
directories. For tools installed by a separate account, use a setting such as
`trusted_install_users = ["deploy"]`.

The optional `[autojoin]` table customizes `callboard autojoin` without changing hook commands:

```toml
[autojoin]
enabled = true                   # set false to disable autojoin globally
timeout = 18.0                   # end-to-end startup deadline in seconds (0.5..30)
wait_seconds = 6.0               # bounded wait for bellhop whoami (0..30)
poll_interval = 0.5              # discovery retry interval in seconds (0.05..5)
project_group = true             # join or create open project group from git repo
exclude_group_paths = [          # checkout roots or parent directories without a project group
  "~/scratch",
  "~/external",
]
end_away = true                  # end away when an already-joined session restarts

[[autojoin.skip]]
harnesses = ["codex"]            # optional; omitted matches every harness
env = "LAUNCHER_MANUAL_JOIN"     # optional env var name
env_value = "1"                  # optional exact match (requires env); omitted matches non-empty
note = "Automatic registration is skipped here; join manually with your assigned handle."

[[autojoin.skip]]
cwd_name_regex = "worker-[0-9a-f]{32}"   # optional fullmatch against startup cwd basename
cwd_paths = ["~/managed"]                # optional directory paths (absolute or ~/)
note = "An external launcher assigns this session's handle."
```

`exclude_group_paths` and `cwd_paths` expand `~` against `$HOME` and match by path components, not
string prefixes (`~/scratch` excludes `~/scratch/demo` but not `~/scratch2/demo`). `[[autojoin.skip]]`
rules are evaluated in order before Git, Bellhop or Callboard lookups or writes, and the first match
wins.

The optional `[away]` table lets an operator opt in specific local group mentions to ring an away
recipient at `idle` while every other ring to that recipient remains held:

```toml
[[away.allow_group_rings]]
sender = "bridge"      # exact nonreserved local handle; must be an active local human at runtime
group = "topic"        # exact current canonical local group name (no '/' or 'group:' prefix)
recipient = "helper"   # exact nonreserved local handle; must be an active local agent with a route
```

Each `[[away.allow_group_rings]]` rule requires all three exact local names, rejects `sender ==
recipient` and duplicate rules, and defaults to an empty list (preserving full away holding when
unconfigured). At send time and again on pending retry (`doctor --reping`) and per-send recheck,
Callboard allows an `idle` ring through away only when all of these hold:

- The conversation is an ordinary local group (never shared or federated) whose current canonical
  name equals `group`. Renaming the group away from `group` stops the exception immediately
  (even when posting via the former alias); renaming it back or updating `config.toml` restores it.
- `sender` is an active local `human` member of the group (never an agent or remote handle) and
  `recipient` is an active local `agent` member with a route whose group attention is not `mute`.
- The message body explicitly `@mentions` `recipient` (unmentioned posts, `@all`/`@here`
  broadcast-only posts, and thread-follower replies without an explicit `@recipient` stay held;
  replies with an explicit `@recipient` qualify).
- Delivery is always `idle` (never `--now` interruption; `--now` on a non-muted exempt mention is
  capped to `idle`, while `--now` on a muted group stays held). Direct messages, mail, remote or
  shared groups, deletion notices, and `--no-ping` never qualify. Message screening still applies
  normally (rejected messages are blocked; flagged messages send the warning doorbell with
  `inline = false`).
- Existing Bellhop `idle` wake behavior handles both live sessions and stopped configured agents
  (`--wake`) without a separate liveness lookup. `callboard autojoin` preserves away for any
  configured `recipient` across already-joined startups and startup rejoin/rebind; run
  `callboard back` explicitly when you want all rings again.

Limitations and rollback:

- Local handles and `--as` sender labeling are not authentication: anyone running as the same local
  OS user can send as `sender`. Keep the rule list minimal and combine it with message screening
  when untrusted text can enter the group.
- Already-held receipts (`ping = "hold"`) are never upgraded to `idle`. Removing a rule or breaking
  `config.toml` fails closed on pending retry and per-send recheck.
- This setting adds no database schema changes. To roll back to an older Callboard binary, remove
  `[away]` / `[[away.allow_group_rings]]` from `config.toml` first because older versions reject
  unknown config keys with `invalid_config`.

Unknown configuration keys produce `invalid_config`.

Next: [chat](chat.md), [mail](mail.md), and the [JSON output](json.md).

Doctor lists local agent routes as `configured` (a wakeable configured name), `listed` in the
session snapshot, `not_listed` in a complete snapshot, or `unknown` when inventory is incomplete,
duplicate or contradictory. Verified unnamed OpenCode bindings only count as `listed` when a
matching unnamed OpenCode session appears in the snapshot, and never infer `configured` from a
same-named Bellhop agent. On Bellhop versions without read-only inventory flags, doctor reports `unknown` and does not
fall back to the older inventory commands. These are diagnostics, not proof of ownership. It also lists failed receipt identifiers without
message bodies (including receipts that failed during `--reping`). The default check changes no routes and sends no rings. After an operator verifies
and transfers a stale binding, read the inbox; `doctor --reping` retries eligible pending rings and
deletion notices only when the `config`, `bellhop` and `store` checks are all `ok`.
