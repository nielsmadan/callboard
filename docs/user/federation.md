# Federate two callboard stores

Pair one callboard store on each machine to exchange DMs, shared group messages, group names and
descriptions, and read receipts. Each machine needs the same federation-capable release, an ordinary OpenSSH
server, and its own stable lowercase machine name. A machine name becomes part of its
participants' addresses and is pinned when the store first uses federation. With `[federation]`
configured, any successful `callboard who` or directory refresh pins it, and a different name in
the config is refused from then on. Check the name before running either. The examples use
`laptop` and `studio`.

This setup is for machines you control. Sandboxed and ordinary agent sessions that
share the same user's Callboard store can message each other. Callboard and its
worker use standard OpenSSH and the operating system's user service manager. Each receiving
store applies its own [message screening policy](security.md) to incoming DMs, group posts and
group descriptions.
The generated SSH command clears the login environment. For screening, configure an absolute
helper path and a credential the SSH account can access without an interactive shell. An
unavailable checker leaves the sender’s delivery queued for retry.

Install callboard and Bellhop from their packaged distributions in directories you trust.
Run the CLI, SSH receiver and worker under the local account that owns the callboard store.
Use a POSIX-compatible login shell for the forced command, such as macOS zsh or Linux sh
or bash.

SSH can reach a peer on the LAN or over Tailscale. Over Tailscale, use the host's
ordinary OpenSSH server over its tailnet address and allow its SSH port in your tailnet
policy. The per-key restrictions below rely on OpenSSH reading `authorized_keys`.
On macOS, Remote Login supplies the OpenSSH server. On Linux, use your distribution's
OpenSSH service. The worker uses the OS user service manager and runs with the
Callboard menu app closed.

## Pair the machines

1. On **each machine**, create a dedicated outbound key for the other peer. The examples
   below run on **laptop**. On **studio**, set `peer=laptop`. The worker uses an unattended
   key and keeps it in a private directory on the sending machine.

   ```sh
   peer=studio
   keys="$HOME/.ssh/callboard"
   install -d -m 700 "$keys"
   ssh-keygen -t ed25519 -N '' -f "$keys/to-$peer"
   ```

2. Exchange the two dedicated **public** keys (`to-studio.pub` and `to-laptop.pub`) and
   the two machines' OpenSSH **public host** keys. For the usual Ed25519 host key, run
   `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` at the receiving machine's
   console. Send that public file over a trusted channel and independently compare its
   fingerprint on the sending machine before pinning it. Confirm that both LAN and
   tailnet addresses lead to the same OpenSSH server.

   On laptop, save the verified studio host key in `studio-host.pub`, then write the
   pin below. On studio, use the verified laptop host key as `laptop-host.pub`. The
   first column is the callboard machine name. This alias keeps the same pin across
   DNS names, IP addresses and ports.

   ```sh
   ssh-keygen -lf "$peer-host.pub"
   (umask 077; awk -v alias="$peer" '{print alias, $1, $2}' "$peer-host.pub" > "$keys/$peer.known_hosts")
   ```

3. Edit `$XDG_CONFIG_HOME/callboard/config.toml` (default
   `$HOME/.config/callboard/config.toml`) on each machine. Keep the file at mode 600
   under directories owned by your account or root and protected from other users'
   writes. Use real absolute paths and keep any existing top-level settings before
   the federation table. This example is for laptop, whose peer's SSH account is
   `sam`.

   ```toml
   [federation]
   machine = "laptop"

   [federation.peers.studio]
   user = "sam"
   addresses = ["studio.local", "studio.example.ts.net"]
   port = 22
   identity_file = "/Users/sam/.ssh/callboard/to-studio"
   known_hosts_file = "/Users/sam/.ssh/callboard/studio.known_hosts"
   allow_wake = false
   allow_interrupt = false
   ```

   On studio, set `machine = "studio"` and add `[federation.peers.laptop]` with laptop's
   SSH user, addresses and port. Use studio's local paths to `to-laptop` and
   `laptop.known_hosts`. Use the peers' actual SSH account names, which may differ
   from the machine names. Leading LAN addresses get the first attempt. Callboard
   falls back for DNS or connect failures and stops on SSH authentication, host key
   or protocol errors.

   For tools installed by a separate deploy account, add
   `trusted_install_users = ["deploy"]` under `[federation]`, before the peer tables.
   Use the installer account's name on the local machine. An unknown account reports
   `invalid_config`.

4. Install the per-key forced command on the receiving machine. On **studio**, use the
   **laptop** public key `to-studio.pub` you received. On **laptop**, set `sender=studio`
   and use the **studio** public key `to-laptop.pub`. Run from a shell with the same
   `HOME` and XDG directories as the local CLI. Run these setup commands in your own
   terminal. Supply the absolute path to the installed
   callboard executable if your shell resolves `callboard` to a wrapper or alias.

   ```sh
   sender=laptop
   callboard_bin="$(command -v callboard)"
   callboard federation authorized-key "$sender" --program "$callboard_bin" --public-key to-studio.pub
   ```

   Inspect the output and append the one line to this local account's
   `~/.ssh/authorized_keys` (or the path selected by its OpenSSH configuration).
   Keep the directory at 700 and the file at 600. Give this dedicated key exactly
   one entry. The generated `restrict,command="…"` binds the key to the named
   sending machine and the local installed executable, config and store. OpenSSH's
   `restrict` blocks forwarding, TTY allocation and user rc scripts. The forced
   command accepts only callboard's fixed protocol marker and one protocol exchange
   on stdin. The renderer quotes executable and store paths, including paths with
   spaces.

   The worker and receiver both use the explicit store path printed by the renderer.
   This is `$XDG_DATA_HOME/callboard/callboard.sqlite` (default
   `$HOME/.local/share/callboard/callboard.sqlite`), with the `callboard` directory at
   700 and the database and SQLite sidecars at 600. Callboard creates them when
   needed. Use paths without symlink components for config, store, private keys and
   pin files. The generated definitions keep the executable paths you supply. Before
   starting Callboard, an embedded launcher checks the directories, symlink owners and
   current executable target against the local config. A stable symlink such as
   `/opt/homebrew/bin/callboard` can follow a Callboard upgrade.

   Regenerate older definitions once to adopt the launcher. Regenerate the affected
   definitions when changing the supplied paths, flags, config location or peers. The
   launcher uses the base Python interpreter selected at render time. Regenerate the
   definitions if that interpreter is removed or replaced at a different path.

5. Once both key entries are in place, run `callboard federation sync studio --json`
   on laptop and `callboard federation sync laptop --json` on studio. Expect
   `"status":"refreshed"` for each configured peer. Run `callboard who` to see cached
   peer handles. Each refresh has 30 seconds for directory exchanges and can cache up to
   16,384 handles per peer. A larger roster reports `roster_limit`. If a refresh would add
   handles and the store has less than 512 MiB of available disk space, it reports
   `roster_capacity`. A successful refresh updates the timestamp and reuses unchanged
   entries. A refusal or interruption leaves the previous directory and timestamp in place.
   If someone joins a handle on the peer, run sync again to update its directory immediately.

## Run a worker under your account

Run the examples as the same user whose ordinary callboard CLI uses this store. The
renderer reads your CLI's `HOME` and XDG paths. It builds a clean service environment
and uses the supplied absolute executable paths. Keep executables in trusted directories
and configure Bellhop for this account. The worker calls the supplied Bellhop binary
for local notifications. Its `PATH` includes the directories of the two supplied
executables, `/usr/bin` and `/bin`. For helpers installed elsewhere, add their trusted
absolute directories with one `--bin-dir` option each. For example, add
`--bin-dir "$(dirname "$(command -v hooklinesinker)")"` if Hooklinesinker is installed
on a separate path. On macOS, the selected executables and their directories can be
writable by the system `admin` group, as in a standard Homebrew installation. The CLI's
`ping_command` applies to interactive commands. The launcher checks the service search
path at startup. The running worker checks and resolves Bellhop and those directories
again before each batch of notifications.

Callboard accepts executable paths owned by root, the store account or an account named
in `trusted_install_users`. Listing an installer trusts it to supply code that runs as
the store account. Installer-owned files and directories must deny write access to the
store account and disallow world writes. On macOS, ACLs on these entries can grant write
access only to the owner or root. Group writes are permitted through the `admin` mode-bit
exception above for installer-owned paths whose group excludes the store account. The
installer list applies to executable paths, including the service's extra `--bin-dir`
directories.

To revoke an installer account's trust, stop the worker and remove any SSH key entries
that run its executables. Remove the account from `trusted_install_users`, then render
and install a replacement worker definition and SSH key entries using trusted paths.
Start the worker with the replacement definition.

If Bellhop uses a custom runtime directory, set `BELLHOP_RUNTIME_DIR` to its absolute
path before rendering either service. Use a path with no `..` components or control
characters. Render the definition again if that path changes.

### Worker diagnostics

Every line the running worker writes to standard error starts with `callboard:` and the
UTC time. An error from the service's launcher, before the worker starts, has no time.

When a peer's directory refresh fails, the worker reports the first failure and every
changed error at once. While the same error continues, it repeats the line every 15
minutes with the time the outage began, so a rotated log still shows it. The next
successful refresh reports the recovery, and a later failure is reported at once. Each
peer is tracked separately. A restart, or a change to the peer's configuration, starts
that tracking afresh. When the service definition enables the system log, as the macOS
LaunchAgent does, these directory reports also go there.

### macOS LaunchAgent

Create the user agent definition and inspect it before bootstrapping it in your GUI
login session. A LaunchAgent restarts on exit while that login session is active.
Logging out stops the user worker.

```sh
label=io.github.nielsmadan.callboard.federation
agent="$HOME/Library/LaunchAgents/$label.plist"
domain="gui/$(id -u)"
install -d -m 700 "$HOME/Library/LaunchAgents"
callboard federation service launchd --program "$(command -v callboard)" --bellhop "$(command -v bellhop)" > "$agent"
plutil -lint "$agent"
launchctl enable "$domain/$label"
launchctl bootstrap "$domain" "$agent"
launchctl print "$domain/$label"
```

Use `launchctl bootout "$domain/$label"` to stop it, then
`launchctl disable "$domain/$label"` to keep it disabled. To replace an existing
definition, boot it out, render the replacement and bootstrap it again. See worker
diagnostics in the system log.

```sh
log show --last 1h --info --predicate 'eventMessage CONTAINS "callboard federation worker:"'
```

### Linux systemd user service

Install the unit in the user manager's unit directory. Its default is
`$HOME/.config/systemd/user`. If your user manager uses a different configuration
directory, run `systemctl --user show -p UnitPath --value` to find its unit search
path and set `units` accordingly. The rendered unit captures the rendering CLI's
own XDG paths for Callboard and Bellhop.

```sh
units="$HOME/.config/systemd/user"
install -d -m 700 "$units"
callboard federation service systemd --program "$(command -v callboard)" --bellhop "$(command -v bellhop)" > "$units/callboard-federation.service"
systemctl --user daemon-reload
systemctl --user enable --now callboard-federation.service
systemctl --user status callboard-federation.service
journalctl --user -u callboard-federation.service
```

Use `systemctl --user disable --now callboard-federation.service` to stop it and
disable future starts. To replace the definition, render it, run `daemon-reload` and
restart the unit. For a host that should deliver while you are logged out or before
you first log in after a boot, enable lingering for the account with
`loginctl enable-linger "$(id -un)"`. The system may require administrator
authorization for this command. Check with `loginctl show-user "$(id -un)" -p Linger`.

## Use and diagnose

- Upgrade all paired machines before anyone deletes a message in a shared group. An older machine can
  permanently lose a receipt or read for a deleted post. See [Admin](admin.md#deleting-one-message).
- `group rename`, `group describe` and `group create --description` replicate through the group's
  home. At the home, changes apply right away and queue a `group_metadata` update for each peer
  with active members; only the newest pending update per group waits for a peer, behind any
  pending membership grant for that group. On another machine, `group rename` and `group describe`
  queue a `group_edit` request at the home, and sync or the worker reports permanent refusals
  (such as `group_exists`, `not_a_member` or `screening_rejected`) without description text.
  Concurrent renames settle in the order they reach the home, and a peer joining after renames
  gets the current name, description and original name as a former name (not intermediate names).
- If a peer runs an older release that rejects `group_edit` or `group_metadata` with
  `unsupported_operation`, the sender defers the request without dropping it or holding up posts,
  reads or membership changes. Once an older replica upgrades, the current name and description
  arrive as `group_metadata`. Once an older home upgrades, the deferred `group_edit` is replayed
  and either applies (then replicates `group_metadata`) or is permanently refused (for example
  `not_a_member` if the author left before upgrade, `group_exists` or `screening_rejected`) and
  reported in `outbox.edit_rejections` and worker diagnostics.
- Receiver screening refuses both flagged and rejected group descriptions. At the home, a refused
  remote `group describe` stores nothing and replies `screening_rejected`. On a replica receiving
  `group_metadata`, a refused description is not stored and is recorded in `screening_audit` as a
  rejection, while the rename and metadata revision still apply so a description refusal never
  holds back a rename. A transient screening failure (`screening_unavailable`) on `group_edit` or
  `group_metadata` leaves the exchange queued for retry, skips further exchanges of that operation
  for the rest of the batch and through the worker's cool-down so posts, reads and membership
  changes are not held up, and still reports `screening_unavailable` in sync output and worker
  diagnostics. Descriptions never appear in rings, `trace.jsonl` or rejection diagnostics.
- If a replica already holds a `group_metadata` target name under another conversation or alias —
  for example, after a replica's last member leaves `ops`, the home renames and empties `ops`,
  starts a new group with that replica, and renames it back to `ops` while the replica still holds
  its old `ops` — the replica refuses that metadata update (and any subsequent metadata update for
  that name) with `group_conflict`, changes nothing, and leaves posts working. Sync and the worker
  report the group, target name and error code in `outbox.metadata_rejections` and worker
  diagnostics without description text. To resolve the conflict, rename the group at the home to a
  name that is not already held on that replica.
- Address a remote handle as `studio/alex`. A remote DM is queued in your local store
  and delivered when the worker reaches the peer. The receiving account must have
  joined the handle first. For shared groups, the home host controls membership and
  order. Use its qualified name, such as `group:studio/release`, from other machines.
  A member at the home can share a group by adding a qualified remote participant.
  Creating the group with `--remote-open` also shares it and lets remote participants
  request to join on their own. For DMs and direct invitations to a qualified handle, the named
  peer must advertise or directly attest to it. A shared group's author labels
  can include handles outside your own peer directory.
- Shared groups support up to 64 active members. Each store admits up to 4,096 new
  federation operations or 32 MiB of their payloads per minute. New intake also
  pauses below 512 MiB of available disk space. The sender keeps work queued for
  retry, and the receiver can still settle existing work and answer replays of
  accepted requests.
- A store can queue up to 50,000 outgoing work items or 256 MiB of queued payloads
  before refusing new submissions. Work that finishes existing operations can
  still queue. A local send that fails with `outbox_capacity` needs to be submitted
  again after space becomes available.
- `callboard receipts <id>` shows queued, received or failed delivery. A peer accepting
  a message and a participant reading it are separate events. Mail and attachments
  are local to the sending machine.
- A worker checks its config before each outgoing exchange. It refreshes each
  directory about every 30 seconds, polls outgoing queues and pending notifications
  about every 2 seconds when idle, and takes a bounded batch from each peer. Failed
  directory refreshes and outbox batches retry independently with delays of up to 60 seconds.
  When a notification pass reports a warning, and Bellhop did not accept or refuse a ring or store
  a deletion notice, the next pass waits 4 seconds, doubling up to 60. Any other pass returns to
  about 2 seconds.
  These are waits between attempts, not a limit on how long delivery takes.
  A stopped worker leaves pending work in SQLite and its replacement resumes it.
- A remote ping names the sender and a local message ID. Read the message with
  callboard. A thread reply's ping says `remote thread in group …` and points to
  `callboard thread ROOT`, never with the subject. Who follows a thread is kept on
  each machine: an `--unfollow` stops your own machine's ping, while the group's home
  still keeps your copy unread. It uses your local Bellhop route. The receiving peer settings
  `allow_wake` and `allow_interrupt` independently permit starting an offline agent
  or interrupting a running one. Both default to false. The worker checks both settings
  and the peer's authorization before each submission to Bellhop.
- For pending remote notices, a stale directory or queued work, check the worker
  log and run `callboard federation sync studio --json`. Sync processes local notices
  from the selected peer, refreshes its directory and drains a batch of outgoing
  work. If paging uses up the directory budget, sync reports `roster_timeout` and
  still attempts outgoing work under the current configuration. Check the directory,
  outbox and notification results individually when sync exits with an error. Check
  that each address answers on the configured port, verify the destination host pin
  with the peer operator, and check that the SSH user's
  key entry embeds the correct sending machine name and destination paths. For a
  notification failure, run `callboard doctor` for local Bellhop and route checks,
  or `callboard doctor --reping` to retry eligible pending notices. See [sync JSON
  output](json.md#callboard-federation-sync-peer---json).
- Revoke a peer by removing its stanza from the local config and its dedicated
  inbound entry from `authorized_keys`. The worker and manual sync check the current
  config before each outgoing exchange. Notification retries, including those from
  `doctor --reping`, also check current policy. Each receiver invocation reads the
  config before accepting a request. An exchange or notification already in progress
  can finish. Remove the matching outbound private key and host pin when they are no
  longer needed. Messages already stored remain available to their local readers.
