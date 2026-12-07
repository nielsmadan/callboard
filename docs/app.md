# The Callboard app

A macOS menu bar app for looking over direct and group conversations on this machine. It lives in `app/`: the
`Callboard` target holds the windows and the menu bar item, and the `CallboardKit` package holds
everything that can be tested without launching the app (models, the callboard client, the watch
stream, the chat store and the list arrangement).

## What it is, and what it never does

- It observes direct and group chats involving local participants. Shared group history includes
  the messages admitted to at least one participant on this machine, even after that member leaves.
  Remote authors appear with their machine name, for example `studio/alex`.
- It never opens the SQLite store, never writes to it, never joins as a participant, never sends a
  message and never rings anyone. Everything it knows comes from callboard's `admin` commands,
  which only read the store ([Admin](user/admin.md)). Each call is still traced: `trace.jsonl` in
  the data directory gets one line per `admin conversations`, `admin history`, `admin message-status` and `admin watch`
  run, and `callboard log` lists them.
- Opening a conversation marks nothing read in callboard. "New" counts are the app's own, kept in
  the app's preferences.

## How it talks to callboard

The app runs the `callboard` executable and nothing else.

- **Resolving the executable.** The path from Settings, if set, or else the first executable of
  `~/.local/bin/callboard`, `/opt/homebrew/bin/callboard` and `/usr/local/bin/callboard`. While
  none is found, the app looks again every 5 seconds.
- **The watch.** It starts `callboard admin watch --json --interval 0.25` and reads one JSON
  object per line. The first line is a `snapshot` of the conversations. The `messages` lines
  carry new messages and their updated conversation summaries, or no messages and the summary of
  a conversation that was archived or restored. The `message_status` lines
  update delivery and submission for messages in an open thread. A rename, a description change or
  a deleted group arrives as a new snapshot. A new snapshot replaces
  what the app knew. An event kind it does not know is skipped, and a line over 64 MB counts as
  unreadable output.
- **The lifeline.** The app keeps the child's standard input open. Closing it is the stop signal:
  `admin watch` exits when its standard input closes, so the child also ends if the app dies. If
  the child is still running 2 seconds after the pipe closes, the app sends SIGTERM, and SIGKILL a
  second later.
- **Reconnects.** When the stream ends or fails, the feed status shows a warning bar carrying
  the failure reason, and the app starts the watch again after 1, 2, 4, 8, 16, then at most 30
  seconds. The counter resets once a connection has stayed up for 30 seconds. Retries stop for good on these failures: a usage error
  (a callboard without `admin`), `schema_too_new`, `invalid_environment` (a store folder callboard
  rejects), or a schema version the app does not support.
- **Reading history.** Opening a conversation runs `callboard admin history <id> --limit 50
  --messages-only --json`. "Load Older Messages" pages further with `--before`. Live messages
  are appended to the open thread, which keeps at least as many messages as the user has
  loaded. After reconnecting, the app refreshes the status of retained messages by ID in batches
  of up to 200. With an older executable it refreshes those statuses by paging through history.
  If the store file is replaced at the same path, the app reloads the thread from the replacement.
- **The store folder.** A folder set in Settings becomes `XDG_DATA_HOME` for the child process.
  A leading `~` stands for your home folder (in the executable path too); a folder that is still
  not absolute shows a failure instead of starting the watch. Changing the folder, or the
  executable, restarts the feed. For federation, choose the data home containing the local
  `callboard/callboard.sqlite` used by the worker. The admin feed reads its federation details
  from the database and needs only the store location.

The objects are described in [JSON output](user/json.md#callboard-admin-watch---json). The
envelope's `schema_version` is 1; admin output only gains fields.

## Delivery status

Federated messages show the status of each known destination under the message. Queued messages are
waiting for delivery. Received means the destination stored the message. A failed delivery may show
its reason on hover. Unconfirmed means delivery was in progress when the member was removed, and the
home has yet to confirm the outcome. For a post to a remote group, the Group home line reports the
home's acknowledgement of the submission. Destination delivery, group submission and read receipts
track different events.

## What counts as new

- A conversation's new count is how many of its messages the app has not shown to you. Marks are
  kept per store folder, so pointing the app at another store does not mix them up.
- The first snapshot that holds any conversation of any kind (mail threads included) sets the
  store's baseline: what is already there counts as seen. After that, a conversation the app has
  no mark for counts all its messages as new.
- Messages count as viewed while a conversation is selected and you can see it: the main window
  is visible and key, the app is active, and the screen is awake and unlocked. Opening the window
  marks the selected conversation viewed.
- The menu bar item shows the total over active chats, those not archived (`99+` above 99,
  nothing at zero); the popover lists the sections with their counts, on the same basis. Unread
  counts of archived chats are kept and shown on their rows in the Archive tab. While the feed is
  reconnecting or has stopped, the item shows a warning icon and its tooltip says why.
  Right-clicking the item opens a menu with Open Callboard, Settings and Quit.

## Descriptions, renames and deletes

- A group's description shows under its name in the conversation's header, up to two lines that
  can be selected, and in full as a tooltip. A group without one shows nothing.
- When a group is renamed, the feed lists it under its new id with the old ids as `aliases`. The
  app moves its view marks to the new id, so the new count stays as it was, and if the group is
  open the selection follows it. The open conversation's scroll position resets, since its view is
  rebuilt.
- A group deleted with `callboard group remove NAME --force --as HUMAN`
  ([Admin](user/admin.md#deleting-a-group)) disappears from the list with the next snapshot, and
  is closed if it was open.
- Renaming, describing and deleting stay in the CLI; the app only shows them.

## Chats and Archive

A picker above the list switches between two tabs. **Chats** holds the conversations that are
not archived; **Archive** holds the ones an operator archived with
`callboard archive group:ops --as <human>` ([Admin](user/admin.md#archiving-conversations)). The
app only shows the state: it cannot archive or restore, and mail threads are in neither tab.

- The tabs follow the live feed: archiving or restoring a conversation moves it between them
  without a restart, whether or not a message arrives with it. A conversation archived while
  open is closed, since it no longer belongs to the tab.
- Both tabs use the same list modes and keyboard navigation (below), and open a conversation's
  history the same way, in the Archive tab too. Unread counts survive archiving and restoring.
- An empty tab says "No active chats" or "No archived chats". When every chat is archived, the
  sidebar and the picker stay, so the Archive tab is still reachable.
- Switching tabs clears the selection.

## List modes

- **Groups and direct messages** (Cmd-1): a Groups section and a Direct messages section, each
  sorted by title.
- **Most recent first** (Cmd-2): one list ordered by the latest message. Conversations without
  messages follow, by title.

Cmd-Shift-L toggles between them, Opt-Down and Opt-Up step through the list, Opt-Shift-Down jumps
to the next conversation with new messages and Cmd-Shift-Up loads older messages. The shortcuts
can be rebound in Settings. The chosen mode is a Settings preference too.

## Development

From the repository root, `just app <recipe>` runs a recipe of `app/Justfile`:

| Recipe | Does |
|---|---|
| `just app setup` | resolves packages and checks that swiftformat, swiftlint, xcodebuild and periphery are installed |
| `just app check` | format check, lint, a warning-free build, the kit tests and the unused-code scans |
| `just app build` | builds the app into `app/build` |
| `just app run` | builds and launches the app |
| `just app demo` | seeds a demo store, see below |

The repository's `just check` and `just coverage` never build the app, but they check that the
kit's JSON fixtures match the Python goldens and run the demo script.

### A demo store

`just app demo` builds a store that never touches your own data and never rings anyone. It runs
`app/scripts/demo.py` on the repository's Python through `uv run`, which wipes
`app/build/demo-data` and fills it with six local human participants, four groups, five
direct-message conversations and 70 messages, including a reply, an attachment and a multi-line
Markdown message. It archives the `design` group (`--small` archives nothing). The remote DM with
`studio/alex` and the `studio/handoff` group show simulated
queued, received, failed and unconfirmed deliveries and a pending group submission. Every callboard it runs gets `HOME`,
`XDG_DATA_HOME`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME` inside the target, and the config sets
`ping_command = ["false"]`, so even a stray ping cannot reach bellhop.

```
$ just app demo
seeded <repo>/app/build/demo-data/data
Settings -> Store folder: <repo>/app/build/demo-data/data
Settings -> callboard path: <repo>/.venv/bin/callboard
```

(`<repo>` stands for the checkout's absolute path.) To see the archived `design` group in the app:

1. Run `just app demo` and keep the two printed paths.
2. Run `just app run` to launch the app, and open Settings from its menu bar item.
3. Paste the paths into the Store folder and callboard path fields.
4. Open the main window and choose Archive in the picker above the list.

Options, passed after the recipe name:

- `--live` keeps posting a message every 1 to 3 seconds to a random conversation until Ctrl-C.
- `--small` seeds 2 groups, 1 direct-message conversation and 6 messages.
- `--target DIR` seeds elsewhere; the script refuses a folder outside `app/build` and the system
  temp directory.
- `--callboard CMD` is the command that runs callboard (default `uv run --project <repo>
  callboard`). Quote a command with spaces: `just app demo --callboard "uv run callboard"`.
  The full demo checks that the selected command can join and list conversations in a store
  compatible with the checkout before replacing any existing demo data. Use the checkout's
  callboard for the full demo or `--small` to seed local conversations with an older executable.

## Troubleshooting

- **"callboard was not found".** The status lists where the app looked. Install callboard
  (`just install-editable` puts it in `~/.local/bin`), or choose the executable in Settings. The
  app looks again every 5 seconds, so a fresh install needs no restart.
- **A usage error from `admin watch`, or "schema".** The callboard on the path is older than the
  app and has no `admin` commands (or a newer one speaks a newer schema). Install the matching
  callboard and restart the app.
- **"No chats yet".** The feed is live (or reconnecting, which the status bar says) but the store
  holds no direct or group conversations. The message names the store file the app watches; check that the Settings store folder is the
  `XDG_DATA_HOME` your agents use. Run `callboard admin conversations` with the same
  `XDG_DATA_HOME` to see what the store holds.
- **Logs.** The app logs to the unified log under the subsystem `com.nielsmadan.Callboard`,
  categories `feed`, `client` and `ui`.
