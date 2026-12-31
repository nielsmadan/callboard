# 0017 — Built-in startup autojoin

Date: 2026-12-29
Status: accepted

## Context

Sessions across Claude Code, Codex, Antigravity, Cursor and Pi often want to join Callboard
automatically at startup, keep any existing handle (ending away on restart), pick a collision-safe
handle for unnamed sessions, optionally join or create a project group, and emit an advisory note
in the calling harness's `SessionStart` format. Previously that logic had to live in external
wrapper scripts that shelled out repeatedly to `callboard` and `bellhop`.

## Decision

Add a generic, opt-in `callboard autojoin` subcommand and optional `[autojoin]` settings in
`config.toml`:

- **Generic settings, no private policy in Callboard.** Deployment-specific exclusions live in
  `config.toml` (`enabled`, `exclude_group_paths` matched by path components with `~` expansion,
  and ordered `[[autojoin.skip]]` rules matching `harnesses`, `env`/`env_value`, `cwd_name_regex`
  and `cwd_paths`). Ordered skip rules are evaluated before Git, Bellhop or Callboard lookups or
  writes so launcher-managed sessions stand down regardless of startup ordering. Hook installation
  stays in each user's harness configuration.
- **Single end-to-end startup deadline.** `timeout` (default `18s`, overridable with `--timeout`)
  bounds stdin reading (including non-closing pipes), Git subprocesses (process-group killed on
  timeout), Bellhop discovery and refresh calls, SQLite `busy_timeout`, away return and project
  group operations so hooks finish below 20s hook / 25s extension limits with no background writes
  after return. Post-join timeouts report the actual join state alongside a warning.
- **Shared guarded join semantics.** `callboard join` and `callboard autojoin` share
  `callboard.identity.join_agent`, preserving `auto_reclaim_handles`, native-route provenance and
  route-conflict behavior without duplicating logic or shelling out.
- Amended 2026-12-30 by [0018](0018-away-group-rings.md): `callboard autojoin` keeps the away state
  of a handle that is a configured `[[away.allow_group_rings]]` recipient instead of ending it.
- **Advisory hook exit behavior.** Startup outcomes exit `0` so harnesses display the note instead
  of dropping stdout as a hook error. Malformed or unreadable `config.toml` fails closed before any
  lookups or writes: in hook mode it emits the selected harness-shaped advisory and exits `0`; with
  `--json` it returns the standard exit `2` `invalid_config` envelope. CLI usage errors always exit
  `2`. `("autojoin",)` skips `trace.jsonl` so stand-down performs zero filesystem writes.

## Consequences

- Any Callboard user can enable startup registration with one command in their harness hook and
  zero external wrapper scripts.
- Existing `callboard join` contracts remain unchanged.
