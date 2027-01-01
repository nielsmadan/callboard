# Changelog

User-facing changes to callboard. While it is on `0.x`, a minor release may break things.

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 0.9.0 - 2027-01-01

### Features

- Add an optional installer that keeps the bundled agent skill current (#71)
- Show which groups are open to local participants and paired machines (#72)
- Leave mail out of the app's watch feed with admin watch --chats-only (#74)

### Fixes

- Show missed messages when a live one arrives during a reconnect (#58)
- Refuse an empty --as and leave no trace of mistyped untraced commands (#60)
- Keep federation running when the last store connection closes during its file check (#62)
- Timestamp federation worker errors and stop repeating directory failures (#63)
- Stop admin watch on a newer schema and keep its cursor on archive events (#66)
- Keep a clean worker stop during directory checks (#67)
- Let Retry recover an open chat and find a moved callboard (#70)
- Refuse to take over an agent's handle unless its route is confirmed gone (#69)
- Keep edited copies when an attachment is opened again (#73)

## 0.8.0 - 2026-12-30

### Features

- Allow configured local human group mentions to ring away recipients (#46)

### Fixes

- Protect unread recipients and configured bellhop agents during prune (#41)
- Harden unstarted rings, status batch warnings and settle deadlines (#43)
- Verify OpenCode routes, refresh failed receipts and gate doctor --reping (#45)
- Harden retired group visibility, recreation archive state and group info counts (#47)
- Check receiver clock for shared away and verify OpenCode @here routes (#48)
- Harden group CLI output, project escaping and create screening lock (#49)
- Evaluate paired DM timed away at receiver clock (#50)
- Deduplicate federation worker notice warnings and apply retry backoff (#51)
- Match qualified recipient mentions in paired direct messages (#52)
- Count each message once in the redaction verification scan (#53)
- Keep the page size and archived conversations in admin hints (#54)
- Keep an idle federation worker from exiting while the store is busy (#55)
- Correct the bundled skill and user guides (#56)
- Correct the first-run and rollback docs (#57)

## 0.7.0 - 2026-12-29

### Features

- Allow renaming and describing shared groups across paired machines (#22)
- Admit missing configured bellhop agents on local direct messages (#29)
- Add built-in startup autojoin command (#30)
- Support exact native-session joins and routing for OpenCode (#32)

### Fixes

- Distinguish ring failures from bellhop warnings (#21)
- Tighten helper packaging and formula tag validation (#25)
- Use read transaction for peek message and thread reads (#26)
- Tighten CLI diagnostic error output and hints (#27)
- Allow unrelated session harnesses during handle reclaim (#31)
- Use exact session delivery for invitations (#34)
- Harden message deletion display, reason checks, read evidence and batch rechecks (#35)
- Centre search previews on the matched text and skip unused output work (#37)
- Report OpenCode contacts and away rings truthfully (#38)
- Report unreadable attachments and remove interrupted copies (#39)

## 0.6.0 - 2026-12-26

### Features

- Delete one message with a recorded reason (#14)
- List direct messages that never reached their agent (#16)
- Allow message deletion without screening (#19)

### Fixes

- Read message text from stdin when TEXT is a dash (#15)
- Stop ringing agents for messages they have already read (#18)

## 0.5.0 - 2026-12-22

### Features

- Upgrade store for reclaim; rollback requires a backup
- View remote stores in the app
- Support antigravity sessions

### Fixes

- Keep federation paths stable across upgrades
- Isolate federation renderer test interpreter (#7)
- Build the app against Xcode's SDK under git hooks

## 0.4.0 - 2026-12-12

### Features

- Add topic threads to direct messages and groups
- Add @all and @here group mentions
- Trust installer accounts for federation

## 0.3.0 - 2026-12-10

### Features

- Add participant pruning
- Screen Callboard messages with Camlock
- Include the camlock helper in callboard releases
- Add live session invitations
- Federate callboard messaging across machines
- Find, archive and search conversations
- Add group lifecycle commands, attention levels and history filters
- Add away auto-reply with held rings

### Fixes

- Migrate invitation-only stores
- Accept both argparse choice renderings in the attention level test (#5)

## 0.2.0 - 2026-11-28

### Features

- Add open groups

## 0.1.0 - 2026-11-21

### Features

- Add the store, identity, and direct and group chat
- Add mail threads
- Add attachments and json output
- Ring recipients through bellhop
- Bundle the agent skill and add user guides
- Add the live end-to-end smoke against real agents
- Add a trace log
- Add the read-only admin conversations, history and watch commands
- Add the Callboard macOS viewer app

### Fixes

- Harden ringing, deadlines and receipts against bellhop's real contract
- Close the gaps the final reviews found in output, attachments, identity and deadlines

