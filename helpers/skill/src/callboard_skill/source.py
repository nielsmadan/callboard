import sys
from importlib.metadata import Distribution, distributions
from pathlib import Path

from flyrail import Bundle, BundleEntry, BundleIdentity, SkillArtifact, TreeContent

BUNDLE_ID = "callboard-skill"
SKILL = "callboard"
EXECUTABLE_BITS = 0o111


class SkillError(Exception):
    pass


def _version(item: Distribution, where: str) -> str:
    try:
        metadata = item.metadata
        version = metadata["Version"].strip() if "Version" in metadata else ""
    except (OSError, ValueError) as error:
        raise SkillError(f"cannot read callboard's package metadata in {where}: {error}") from error
    if not version:
        raise SkillError(f"callboard's package metadata in {where} names no version; reinstall it")
    return version


def _distribution(site_packages: Path | None) -> Distribution:
    where = "this environment" if site_packages is None else str(site_packages)
    path = sys.path if site_packages is None else [str(site_packages)]
    matches = list(distributions(name="callboard", path=path))
    found = {
        (Path(str(item.locate_file("callboard"))).resolve(), _version(item, where)): item
        for item in matches
    }
    if not found:
        raise SkillError(
            f"no callboard package in {where}; install callboard-skill beside callboard, "
            "or name callboard's folder with --site-packages"
        )
    if len(found) > 1:
        listed = ", ".join(sorted(f"{version} in {folder.parent}" for folder, version in found))
        raise SkillError(f"more than one callboard package in {where}: {listed}")
    return next(iter(found.values()))


def _entry(path: Path, root: Path) -> BundleEntry:
    name = path.relative_to(root).as_posix()
    if path.is_dir():
        return BundleEntry(name)
    return BundleEntry(name, path.read_bytes(), bool(path.stat().st_mode & EXECUTABLE_BITS))


def packaged_skill(site_packages: Path | None) -> Bundle:
    distribution = _distribution(site_packages)
    root = Path(str(distribution.locate_file("callboard/_skills"))) / SKILL
    if not (root / "SKILL.md").is_file():
        raise SkillError(f"callboard {distribution.version} has no bundled skill at {root}")
    return Bundle.from_artifacts(
        BundleIdentity(BUNDLE_ID, distribution.version),
        [
            SkillArtifact(
                SKILL, SKILL, TreeContent(_entry(path, root) for path in sorted(root.rglob("*")))
            )
        ],
    )
