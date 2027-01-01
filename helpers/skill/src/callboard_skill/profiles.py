import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from callboard_skill.source import SKILL, SkillError

ENTRY_PATH = ("skills", SKILL, "harnesses")


@dataclass(frozen=True, slots=True)
class Profile:
    file: Path
    sources: tuple[object, ...]
    entry: Path | None


def _sibling(root: Path, name: object) -> Path:
    if not isinstance(name, str) or name in {"", ".", ".."} or set(name) & set("/\\\0"):
        raise ValueError(f"extends must name a profile in {root}; got {name!r}")
    return root / ("loadout.toml" if name == "default" else f"{name}.toml")


def _table(root: Path, path: Path) -> dict[str, object]:
    file = path.resolve(strict=True)
    if file.parent != root or not file.is_file():
        raise ValueError(f"{path} is not a file in {root}")
    try:
        return tomllib.loads(file.read_bytes().decode())
    except (ValueError, RecursionError) as error:
        raise ValueError(f"cannot read {path}: {error}") from error


def _chain(root: Path, manifest: Path) -> list[tuple[Path, dict[str, object]]]:
    chain: list[tuple[Path, dict[str, object]]] = []
    path = manifest
    while True:
        table = _table(root, path)
        if any(path.samefile(seen) for seen, _ in chain):
            raise ValueError(f"profiles extend each other in a circle: {path}")
        chain.append((path, table))
        if "extends" not in table:
            return chain
        path = _sibling(root, table["extends"])


def _removed(table: dict[str, object]) -> set[tuple[str, ...]]:
    names = table.get("remove")
    return {
        tuple(part.strip().strip("\"'") for part in name.split("."))
        for name in (names if isinstance(names, list) else [])
        if isinstance(name, str)
    }


def _names_harnesses(table: dict[str, object]) -> bool:
    skills = table.get("skills")
    entry = skills.get(SKILL) if isinstance(skills, dict) else None
    return isinstance(entry, dict) and "harnesses" in entry


def _profile(root: Path, manifest: Path) -> Profile:
    sources: tuple[object, ...] = ()
    entry: Path | None = None
    for file, table in reversed(_chain(root, manifest)):
        if any(ENTRY_PATH[: len(path)] == path for path in _removed(table)):
            entry = None
        if "source" in table:
            declared = table["source"]
            sources = tuple(declared) if isinstance(declared, list) else ()
        if _names_harnesses(table):
            entry = file
    return Profile(manifest, sources, entry)


def _profiles_using(manifest: Path) -> Iterator[Profile]:
    root = manifest.parent.resolve()
    try:
        yield _profile(root, manifest)
    except (OSError, ValueError) as error:
        raise SkillError(
            f"cannot tell which sources {manifest} uses: {error}. Restore or correct that file, "
            "then run this again"
        ) from error
    for path in sorted(root.glob("*.toml")):
        try:
            profile = _profile(root, path)
            inherits = profile.entry is not None and profile.entry.samefile(manifest)
        except (OSError, ValueError):
            continue
        if inherits and not path.samefile(manifest):
            yield profile


def _skill_folder(root: Path, raw: str, home: Path) -> Path:
    if raw == "~" or raw.startswith("~/"):
        return (home / raw[2:].lstrip("/")).resolve() / "skills"
    return (root / Path(raw).expanduser()).resolve() / "skills"


def _holds_skill(folder: Path) -> bool:
    try:
        (folder / "SKILL.md").stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _same(one: Path, other: Path) -> bool:
    return one == other or (one.exists() and other.exists() and one.samefile(other))


def _copy_in(folder: Path, own: Path) -> Path | None:
    names = [f"{SKILL}.local"] if _same(folder, own) else [SKILL, f"{SKILL}.local"]
    return next((folder / name for name in names if _holds_skill(folder / name)), None)


def other_copy(manifest: Path, own: Path, home: Path) -> Path | None:
    for profile in _profiles_using(manifest):
        for source in profile.sources:
            match source:
                case {"use": list(use)} if "skills" not in use:
                    continue
                case {"path": str(raw)}:
                    try:
                        copy = _copy_in(_skill_folder(manifest.parent, raw, home), own)
                    except (OSError, ValueError, RuntimeError) as error:
                        raise SkillError(
                            f"cannot check the source {raw!r} of {profile.file} for another "
                            f"{SKILL} skill: {error}. Correct that source, then run this again"
                        ) from error
                    if copy is not None:
                        return copy
    return None
