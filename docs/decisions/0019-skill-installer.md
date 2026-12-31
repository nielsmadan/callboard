# 0019 — An optional installer for the bundled skill

**Status:** accepted

**Recorded:** 2026-12-31

## Context

The agent skill ships inside the wheel, and users copied it into their agent's skills folder by
hand. Copies went stale after upgrades, and a separately kept guide drifted from the packaged one.

## Decision

- **A companion package, `callboard-skill`, in `helpers/skill`.** It installs, checks, updates and
  removes the skill through Flyrail's public Python library. Callboard itself stays free of
  runtime dependencies and gains no command.
- **One source.** The companion carries no copy of the skill. It reads the files of the `callboard`
  distribution in its own environment, or of the one in the folder given with `--site-packages`.
  It does not guess from the `callboard` on `PATH`, because a launcher need not sit beside its
  package.
- **The user picks each skills folder** and updates or removes the skill there by naming it.
  Nothing happens to all of them at once.
- **Content it did not install, or that was edited, is a conflict.** There is no option to
  overwrite or adopt it. Flyrail also treats a missing folder as edited; the companion goes on in
  that one case, since nothing is left to lose, so moving an edited copy away is the way out.
- **It owns `DIR/callboard` and nothing beside it.** Flyrail's skill targets manage the whole
  skills folder as one resource: a linked neighbour then blocks every change, and each change
  rewrites the other skills. The companion renders the skill as a tree of its own instead.
- **Its state is its own,** under `$XDG_DATA_HOME/callboard-skill`, with one Flyrail store for each
  folder. Flyrail never forgets a path it was once asked to manage and refuses paths nested in it,
  so with a shared store one mistyped folder could block a good one for good.

## Consequences

- A folder that Loadout generates is not a place for it. Installing into a Loadout source waits for
  a Flyrail release that writes the skill entries current Loadout versions read.
- Losing the state folder leaves installed skills in place as content nobody owns.
