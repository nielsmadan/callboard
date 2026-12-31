# Callboard skill installer

`callboard-skill` puts the agent skill that ships inside Callboard into a skills folder you
choose, and keeps it current. It is optional: Callboard works without it, and it needs no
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
| `callboard-skill status` | lists each install with its version and state; exits 1 unless all are `current` |
| `callboard-skill update DIR` | brings one install to the packaged skill |
| `callboard-skill remove DIR` | removes one install; needs neither Callboard nor its skill |

`DIR` is the folder that holds an agent's skills, for example `~/.claude/skills` for Claude Code or
`~/.agents/skills` for Codex and OpenCode. If a tool such as
[Loadout](https://github.com/nielsmadan/loadout) generates that folder, keep the skill in that
tool's own source instead; this command does not manage it there.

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

### What it leaves alone

- A `callboard` skill it did not install, even an identical one, is never taken over. Move your
  copy or link away first, or choose another folder.
- An installed skill that you edited is neither updated nor removed. To go on, move the edited
  folder elsewhere and run the command again; your version stays where you moved it.
- Other skills and files in the folder are not touched, and may be links.

If you want to move a skills folder, `remove` the install first and install again in the new place.

### When a change stops part-way

`status` shows `interrupted`. Fix the cause that the command named, then run `update` to finish or
`remove` to undo. The `callboard` folder can be missing until you do.

An unfinished change can only be completed from a version it knows. If you edited or replaced the
`callboard` folder meanwhile, move your version to another place before you run the command again.
That may not be enough, for example when no backup of the earlier skill exists. The command then
stops, keeps everything, and names the folders with its records and working files. Do not delete
them: they can hold the only copy of the earlier skill. That skills folder cannot be used for an
install until the change is finished; other folders are not affected. Flyrail's
[lifecycle guide](https://github.com/nielsmadan/flyrail/blob/python-v0.7.0/python/docs/lifecycle.md#filesystem-boundary)
says which versions it can recover from.

The record of installs is in `$XDG_DATA_HOME/callboard-skill` (default
`~/.local/share/callboard-skill`), apart from Callboard's own data. Keep that folder while anything
is installed: without it the installed skills count as yours, and the command leaves them alone.
Remove the installs before you uninstall the package.
