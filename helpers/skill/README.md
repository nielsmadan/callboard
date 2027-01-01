# Callboard skill installer

`callboard-skill` puts the agent skill that ships inside Callboard into a skills folder or a
[Loadout](https://github.com/nielsmadan/loadout) source you choose, and keeps it current. It is
optional: Callboard works without it, and it needs no
message store, running agent or Bellhop. It uses
[Flyrail](https://github.com/nielsmadan/flyrail) (`pyflyrail` on PyPI) to track what it installed.

## Install

Releases do not carry this package yet. Build both wheels from a checkout or an unpacked source
archive, then install them into one environment:

```sh
uv build --wheel --out-dir dist .
uv build --wheel --out-dir dist helpers/skill
uv tool install dist/callboard-*.whl --with dist/callboard_skill-*.whl \
  --with-executables-from callboard-skill
```

The skill always comes from the `callboard` package in the same environment. For a Callboard it
cannot be installed beside, such as Homebrew's, install the helper on its own and name that
Callboard's `site-packages` folder on each `install`, `status` and `update`:

```sh
uv tool install dist/callboard_skill-*.whl
callboard-skill install ~/.claude/skills \
  --site-packages "$(brew --prefix callboard)/libexec/lib/python3.13/site-packages"
```

If the folder holds no `callboard` package, or more than one is found, the command stops. It never
takes the skill from another copy.

## Use

| Command | What it does |
| --- | --- |
| `callboard-skill install DIR` | puts the skill at `DIR/callboard` |
| `callboard-skill install --loadout SOURCE --harness NAME` | puts it into a [Loadout source](#loadout); repeat `--harness` for more agents |
| `callboard-skill status` | lists each install with its version and state; exits 1 unless all are `current` |
| `callboard-skill update DIR` | brings one install to the packaged skill |
| `callboard-skill remove DIR` | removes one install; needs neither Callboard nor its skill |

With `--dry-run`, `install`, `update` and `remove` print what they would change and stop.

`DIR` is the folder that holds an agent's skills, for example `~/.claude/skills` for Claude Code or
`~/.agents/skills` for Codex and OpenCode. If Loadout generates that folder, use `--loadout`
instead. For `update` and `remove`, `DIR` is a folder that `status` lists.

After you upgrade Callboard, run `status`, then `update` for each install that differs from it. A
changed skill counts as different even when Callboard's version is the same. Agent sessions read
the skill when they start.

```
$ callboard-skill install ~/.claude/skills
installed: callboard 0.8.0 skill at /home/u/.claude/skills/callboard
next: start a new agent session to load it
$ callboard-skill status
/home/u/.claude/skills  0.8.0  current
```

### Loadout

SOURCE is the name of a `[[source]]` in your global Loadout setup. The command writes the skill to
`skills/callboard/` in that source, and a `[skills.callboard]` entry that selects the harnesses you
named to the manifest of the active profile. It prints both places before it writes. It never runs
Loadout, so run `loadout sync --global` after every install, update and removal. Until then your
agents keep what they had.

```
$ callboard-skill install --loadout local --harness claude --harness codex
Loadout source 'local', profile 'default', for claude, codex:
  write [skills.callboard] in /home/u/loadout/loadout.toml
  write /home/u/loadout/skills/callboard
Other profiles and projects using this source may also receive its content.
installed: callboard 0.9.0 skill at /home/u/loadout/skills/callboard
next: run `loadout sync --global`; your agents see the change only after that
$ loadout sync --global
wrote /home/u/.claude/skills/callboard/SKILL.md
wrote /home/u/.codex/skills/callboard/SKILL.md
2 written, 8 unchanged
$ callboard-skill status
/home/u/loadout/skills  0.9.0  current  (Loadout source 'local', profile 'default', for claude, codex)
```

To update or remove it, name the folder from `status`, here `/home/u/loadout/skills`.

Nothing changes if the command finds one of these:

- a `callboard` skill or `[skills.callboard]` entry that it did not install, in the source or in a
  profile that yours extends
- a `callboard` skill in another source of the profile
- a harness that the active profile does not enable
- a Loadout setup it cannot read, which it names

If you edited the `[skills.callboard]` entry, the message says what it must hold. If the setup now
uses another profile, `update` stops: run `remove`, then install again. Also run `remove` before
you move the Loadout folder or a source folder; if it has already moved, move it back for that.

`remove` stops, and changes nothing, while another `callboard` skill depends on the entry, such as
your installed copy in a source folder that you moved. Without the entry, Loadout would give that
copy to every harness. `remove` names the copy and never deletes it.

If another profile drops the entry with `remove = ["skills.callboard"]`, delete that line after the
removal: Loadout refuses to sync a profile that removes something its parent does not have.

Other profiles and projects that use the source may get the skill too. Other skills, links and
instructions in the source are not touched, also not instructions called `callboard`.

The installer needs a Loadout that reads `harnesses` in skill entries, which is 0.13 or later.

On a disk that ignores case, as on most Macs, spell the folder in Loadout's `config.toml` exactly as
it is on disk. With another spelling, pyflyrail 0.7.1 stops an install part-way with "Loadout
routing input changed". If that happens, run
`remove`, correct the spelling, and install again; or keep the spelling and run `update` before you
sync.

### What it leaves alone

- A `callboard` skill it did not install, even an identical one, is never taken over. Move your
  copy or link away first, or choose another folder.
- An installed skill that you edited is neither updated nor removed. To go on, move the edited
  folder elsewhere and run the command again; your version stays where you moved it.
- Other skills and files in the folder are not touched, and may be links.

If you want to move a skills folder, `remove` the install first and install again in the new place.

### When a change stops part-way

`status` shows `interrupted`. Fix the cause that the command named, then run `update` to finish or
`remove` to undo. The `callboard` folder can be missing until you do, so sync Loadout only after
that.

An unfinished change can only be completed from a version it knows. If you edited or replaced the
`callboard` folder meanwhile, move your version to another place before you run the command again.
That may not be enough, for example when no backup of the earlier skill exists. The command then
stops, keeps everything, and names the folders with its records and working files. Do not delete
them: they can hold the only copy of the earlier skill. That skills folder cannot be used for an
install until the change is finished; other folders are not affected. Flyrail's
[lifecycle guide](https://github.com/nielsmadan/flyrail/blob/python-v0.7.1/python/docs/lifecycle.md#missing-destinations-and-interrupted-recovery)
says which versions it can recover from.

The record of installs is in `$XDG_DATA_HOME/callboard-skill` (default
`~/.local/share/callboard-skill`), apart from Callboard's own data. Keep that folder while anything
is installed: without it the installed skills count as yours, and the command leaves them alone.
Remove the installs before you uninstall the package.
