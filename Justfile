bellhop_commit := "f6eef6e157de96eca5bbd52c9bb0538da08504ce"
bellhop_repo := env("BELLHOP_REPO", justfile_directory() / "../../bellhop/dev1")
pytest_max_workers := "2"

[private]
default:
    @just --list

setup:
    @uv sync --locked --all-groups
    @lefthook install

test:
    @uv run --locked pytest -n auto --maxprocesses={{pytest_max_workers}} -q

coverage:
    @uv run --locked pytest -n auto --maxprocesses={{pytest_max_workers}} --cov --cov-report=term-missing --cov-report=html --cov-report=xml -q

smoke:
    #!/usr/bin/env bash
    set -euo pipefail
    repo="{{bellhop_repo}}"
    commit="{{bellhop_commit}}"
    if ! git -C "$repo" rev-parse --git-dir >/dev/null 2>&1; then
        echo "just smoke: no bellhop git repo at $repo; set BELLHOP_REPO" >&2
        exit 1
    fi
    if ! git -C "$repo" cat-file -e "$commit^{commit}" 2>/dev/null; then
        echo "just smoke: bellhop commit $commit not found in $repo" >&2
        exit 1
    fi
    archive=".cache/bellhop-$commit"
    rm -rf "$archive"
    mkdir -p "$archive"
    git -C "$repo" archive "$commit" | tar -x -C "$archive"
    uv run --locked --with "./$archive" python -m pytest -m smoke -q

check-package:
    @uv run --locked pytest -m packaging -q

lint:
    @uv run --locked ruff check

format:
    @uv run --locked ruff format

typecheck:
    @uv run --locked mypy

check-static:
    @uv run --locked ruff check
    @uv run --locked ruff format --check
    @uv run --locked pylint src/callboard
    @uv run --locked mypy

check: check-static test

build:
    @rm -rf dist build
    @uv build --sdist
    @uv build --wheel dist/callboard-*.tar.gz
    @uv build --out-dir "$PWD/dist" helpers/camlock

# Build the sdists and wheels, then install each Callboard archive into a fresh environment and smoke-test it.
check-dist: build
    #!/usr/bin/env bash
    set -euo pipefail
    version=$(uv version --short)
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    for archive in "dist/callboard-${version}-py3-none-any.whl" "dist/callboard-${version}.tar.gz"; do
        if [ ! -f "$archive" ]; then
            echo "check-dist: $archive was not built" >&2
            exit 1
        fi
        env_dir="$work/$(basename "$archive")-env"
        uv venv --quiet --python 3.13 "$env_dir"
        uv pip install --quiet --no-deps --python "$env_dir/bin/python" "$archive"
        reported=$(cd "$work" && "$env_dir/bin/callboard" --version)
        if [ "$reported" != "callboard $version" ]; then
            echo "check-dist: $archive reports '$reported', expected 'callboard $version'" >&2
            exit 1
        fi
        (cd "$work" && "$env_dir/bin/callboard" --help > /dev/null)
    done

# Render dist/formula/callboard.rb from HEAD's source archive, or from a release tag's GitHub archive.
render-formula tag="":
    #!/usr/bin/env bash
    set -euo pipefail
    name=callboard
    tag={{quote(tag)}}
    formula="dist/formula/$name.rb"
    mkdir -p dist/formula
    if [ -z "$tag" ]; then
        version=$(uv version --short)
        archive="$PWD/dist/formula/$name-$version.tar.gz"
        git archive --format=tar.gz --prefix="$name-$version/" -o "$archive" HEAD
        python3 {{quote(justfile_directory() / "scripts" / "release.py")}} formula "v$version" "$archive" "$formula.tmp"
        awk -v url="file://$archive" -v version="$version" '
            /^  url / && !found { print "  url \"" url "\""; print "  version \"" version "\""; found = 1; next }
            { print }
            END { if (!found) { print "render-formula: no url line in the rendered formula" > "/dev/stderr"; exit 1 } }
        ' "$formula.tmp" > "$formula"
        rm "$formula.tmp"
    else
        work=$(mktemp -d)
        trap 'rm -rf "$work"' EXIT
        curl --fail --location --retry 3 --silent --show-error --output "$work/source.tar.gz" \
            "https://github.com/nielsmadan/$name/archive/refs/tags/$tag.tar.gz"
        python3 {{quote(justfile_directory() / "scripts" / "release.py")}} formula "$tag" "$work/source.tar.gz" "$formula"
    fi

# Install and test dist/formula/callboard.rb through a throwaway Homebrew tap; CI only.
check-formula:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -z "${CI:-}" ]; then
        echo "check-formula installs into Homebrew, so it runs only in CI (with CI set)" >&2
        exit 1
    fi
    name=callboard
    tap="nielsmadan/$name-check"
    formula="dist/formula/$name.rb"
    if [ ! -f "$formula" ]; then
        echo "check-formula: $formula is missing; run just render-formula first" >&2
        exit 1
    fi
    cleanup() {
        brew uninstall --force "$tap/$name" > /dev/null 2>&1 || true
        brew untap --force "$tap" > /dev/null 2>&1 || true
    }
    trap cleanup EXIT
    cleanup
    brew tap nielsmadan/tap
    brew install nielsmadan/tap/bellhop
    brew tap-new --no-git "$tap"
    cp "$formula" "$(brew --repository "$tap")/Formula/$name.rb"
    brew install --build-from-source "$tap/$name"
    brew test "$tap/$name"

check-release-helper:
    #!/usr/bin/env bash
    set -euo pipefail
    shopt -s nullglob
    wheels=(dist/callboard_camlock-*.whl)
    if [ "${#wheels[@]}" -eq 0 ]; then
        echo "check-release-helper: dist/callboard_camlock-*.whl is missing; run just build first" >&2
        exit 1
    fi
    if [ "${#wheels[@]}" -gt 1 ]; then
        echo "check-release-helper: expected one dist/callboard_camlock-*.whl, found ${#wheels[@]}; run just build first" >&2
        exit 1
    fi
    if [ ! -f "${wheels[0]}" ]; then
        echo "check-release-helper: ${wheels[0]} is not a file; run just build first" >&2
        exit 1
    fi
    uv run --isolated --no-project --python 3.13 --no-build-package camlock \
        --with 'camlock==0.3.0' --with "${wheels[0]}" \
        python -I -m unittest discover -s helpers/camlock/tests -v

install:
    @uv tool install --reinstall --force .

install-editable:
    @uv tool install --reinstall --force --editable .

uninstall:
    @uv tool uninstall callboard

# Cut a release with curtains: --dry-run, patch|minor|major or X.Y.Z, --yes.
release *args:
    @LEFTHOOK=0 curtains {{args}}

[positional-arguments]
app *args:
    @cd app && just "$@"

clean:
    @rm -rf dist build .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage .coverage.* coverage.xml
