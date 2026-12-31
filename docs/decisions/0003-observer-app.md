# 0003 — The app observes through `callboard admin`

**Status:** accepted

**Recorded:** 2026-11-21

## Context

A person who runs several agents wants to see every direct and group conversation at once, with a count of what is
new, without joining as a participant. The store is callboard's and its schema is private to it.

## Decision

- The app is an observer, not a participant. It joins nothing, sends nothing and rings nobody.
- It reads through the `callboard` executable's `admin` commands as JSON, not by opening the
  SQLite store. The schema stays private to callboard, the app needs no SQLite or migration
  code, and a store written by a newer callboard fails with `schema_too_new` instead of being
  misread.
- `admin watch` sends a snapshot first, then batches of new messages. A snapshot replaces what the
  app knew; a batch carries the summaries of the conversations it touches, as they stand after
  its last message.
- Amended 2026-12-05: archiving is a conversation property carried on every summary. Archiving
  or restoring sends a batch with no messages, the unchanged cursor and the changed summary, so
  the app moves the conversation between tabs live; snapshots keep archived conversations.
- Amended 2026-12-31: `admin watch --chats-only` leaves out every conversation that is not direct
  or group chat, and the app always asks for it. The filter runs in callboard's queries, so mail is
  in no snapshot, batch or status update, and a change to mail alone causes no resync. Archived
  chats stay. Without the flag the feed carries everything, as before.
- A filtered snapshot says in `other_conversations` whether the store holds conversations of
  another kind, and a change of that value sends a snapshot. The app takes its first snapshot with
  any conversation as the baseline for new counts; without the field, a store that held only mail
  would look empty and its first chat would not count as new. The field is a boolean, so it tells
  neither how much mail there is nor when more arrives.
- An older callboard refuses the flag with a usage error. The app matches that error exactly,
  watches without the flag and hides the mail itself; any other error is reported as before.
- Which messages are new is the app's own record. Marks are kept in the app's preferences,
  scoped by store, and never written to callboard, so observing does not change what agents see
  as read.
- The logic lives in the `CallboardKit` package: models, the client, the watch, the chat store,
  the view tracker and the list arrangement. Its tests drive them with fakes, so no test
  launches the app.
- The app keeps the watch child's standard input open as a lifeline; closing it stops the child,
  including when the app dies.

## Consequences

- A callboard without `admin`, or with a newer schema, shows the app as unavailable until it is
  upgraded; admin output only gains fields, so an older app keeps working against a newer
  callboard and skips events it does not know.
- New counts live in one Mac's preferences: they are not shared across machines and do not
  follow a store that is moved.
- Every reply but one stays well under the app's 64 MiB line limit: bodies are cut at 65,536 characters,
  and a `messages` batch or a `history` page holds at most 4 MB of bodies as emitted.
- The snapshot is the exception: it has no cap. With `--chats-only` it no longer grows with mail,
  but it still grows with the number of chats and their members, and callboard never truncates it.
  Against an older callboard it carries the mail as well. A mail view would need another filter.

## Future directions

Not decided, and none of it is built:

- Read tracking owned by callboard, so the app and agents share one notion of read.
- Joining as a human, to send from the app.
- A relay that lets the app watch a store on another machine.
- Release: Developer ID signing and notarization (the ad-hoc build runs without the hardened
  runtime), a DMG and cask released alongside callboard, and CI for the app.
