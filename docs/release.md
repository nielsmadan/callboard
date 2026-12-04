# Releasing

A release is a signed `v<version>` tag on `main`. [curtains](https://github.com/nielsmadan/curtaincall)
prepares and pushes it from a checkout; GitHub Actions publishes it.

## Cutting a release

```sh
just release --dry-run
just release              # version from the commit messages; or: just release minor, just release 0.2.0
```

`just release` runs curtains 2.4 or later with the policy in
[scripts/release.json](../scripts/release.json), from a clean checkout of `main` that has a working
Git signing key. It runs `just check-static` and `just coverage`, skipping either one the pre-push
hook already passed on the same tree in the last four hours (the hook runs both through `curtains
run`), then sets the version in `pyproject.toml` (`scripts/release.py prepare`), runs `uv lock`,
adds the release's entry to the top of `CHANGELOG.md`, and checks the result with `just build`,
`just check-package` and `just check-release-helper`. It commits those three files as `chore:
release <version>`, tags the commit and pushes branch and tag together. The entry lists the `feat`,
`fix` and `perf` commits since the previous release, and breaking changes; `just release --dry-run`
prints it. Earlier entries are never rewritten.

Release Camlock for Python to PyPI first when raising the helper's minimum version.
`just check-release-helper` installs the helper wheel with that Camlock version and exercises
both scoring modes with simulated provider responses.

## What the tag starts

[release.yml](../.github/workflows/release.yml) runs on a `v*` tag. **verify** and **formula** run
in parallel; **publish** waits for both:

1. **verify** checks that the tag is annotated, on `main` and equal to the project version, runs
   the static checks, the suite with coverage and the packaging test on the tagged source, then
   `just check-dist` from the workflow's own Justfile against it: build the Callboard and helper
   distributions and install both Callboard archives into fresh environments. It also tests the
   helper wheel against the published Camlock minimum.
2. **formula** runs `just render-formula <tag>`, which renders
   [scripts/formula.rb.in](../scripts/formula.rb.in) for GitHub's archive of the tag into
   `dist/formula/callboard.rb`, then `just check-formula`, which runs `brew install
   --build-from-source` and `brew test` on macOS through a throwaway tap. The formula depends
   on `nielsmadan/tap/bellhop`, so bellhop's formula has to be in the tap first, and
   `check-formula` installs it by its full name first, because Homebrew refuses a dependency from
   a tap it does not trust.
3. **publish** creates the GitHub release with wheels and source distributions for Callboard and
   the optional `callboard-camlock` helper, `SHA256SUMS` and the notes, which are the version's
   `CHANGELOG.md` entry as tagged (`curtains ci notes`) plus a compare link.
4. **homebrew** commits the tested formula to
   [nielsmadan/homebrew-tap](https://github.com/nielsmadan/homebrew-tap), unless the tap already
   holds a newer version.

The repository needs the Actions secret `HOMEBREW_TAP_TOKEN`, a token that can push to the tap.
Without it the formula job fails before anything is published.

A run that failed part-way is retried from the Actions page: run the Release workflow from `main`
with the existing tag. `curtains ci publish` completes what is missing and changes nothing that
is already published.

[ci.yml](../.github/workflows/ci.yml) runs the same checks on every push to `main` (and on a manual
run), so a release seldom finds a new failure: `just check-dist` and `just check-release-helper` on
Ubuntu, and on macOS `just render-formula` with no tag, which builds the formula from `git archive`
of `HEAD` with a `file://` url and an explicit `version`, then `just check-formula`. `just
render-formula` is safe to run locally; `just check-formula` refuses to run outside CI, because it
installs into Homebrew.

`.github/workflows/actions.lock` pins every action to a commit; regenerate it with
`gh actions-lock` after changing a workflow.
