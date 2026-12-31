import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from flyrail import (
    Bundle,
    DirectoryStore,
    ErrorCode,
    Family,
    InstallationObservation,
    InstallationResult,
    InstallationTarget,
    LifecyclePreview,
    OperationStatus,
    RenderedArtifact,
    RenderedBundle,
    ResourceAuthority,
    SkillArtifact,
    TargetError,
    apply_preview,
    inspect_installation,
    preview,
    preview_removal,
    recover_installation,
)

from callboard_skill.source import BUNDLE_ID, SKILL, SkillError

LOCK_TIMEOUT = 5.0
FOLDER = "folder"
STORE_NAME = re.compile("[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class Install:
    folder: Path
    store: DirectoryStore

    @property
    def skill(self) -> Path:
        return self.folder / SKILL

    @property
    def target(self) -> InstallationTarget:
        return InstallationTarget(self.store, (("destination", str(self.skill)),))

    def observe(self) -> InstallationObservation:
        return inspect_installation(BUNDLE_ID, self.target)


def _name(folder: Path) -> str:
    return hashlib.sha256(str(folder).encode()).hexdigest()


def _expanded(path: Path) -> Path:
    try:
        return path.expanduser().absolute()
    except RuntimeError as error:
        raise SkillError(f"{path}: {error}") from error


def _physical(path: Path) -> Path:
    return ResourceAuthority(path.resolve()).destination


def chosen(state: Path, path: Path) -> Install:
    folder = _physical(_expanded(path))
    if folder.is_relative_to(state.resolve()):
        raise SkillError(f"{folder} is where callboard-skill keeps its records")
    ours = [parent for parent in folder.parents if parent.name == SKILL]
    if folder.name == SKILL or any((path / "SKILL.md").exists() for path in (folder, *ours)):
        raise SkillError(f"{folder} belongs to a skill; name the folder that holds the skills")
    return Install(folder, DirectoryStore(state / _name(folder)))


def recorded(state: Path) -> tuple[list[Install], list[str]]:
    installs: list[Install] = []
    problems: list[str] = []
    for path in sorted(state.iterdir()) if state.exists() else ():
        if STORE_NAME.fullmatch(path.name) is None:
            continue
        store = DirectoryStore(path)
        try:
            folder = Path((store.read(FOLDER) or b"").decode())
        except (OSError, UnicodeDecodeError) as error:
            problems.append(f"cannot read the record {path}: {error}")
            continue
        if _name(folder) == path.name:
            installs.append(Install(folder, store))
    return sorted(installs, key=lambda install: str(install.folder)), problems


def find(state: Path, path: Path) -> Install:
    wanted = _expanded(path)
    for folder in dict.fromkeys((_physical(wanted), wanted)):
        store = DirectoryStore(state / _name(folder))
        if store.read(FOLDER) is not None:
            return Install(folder, store)
    raise SkillError(f"nothing installed in {wanted}; see callboard-skill status")


def _rendered(install: Install, bundle: Bundle) -> RenderedBundle:
    return RenderedBundle(
        RenderedArtifact(artifact.id, Family.SKILLS, install.skill, artifact.content)
        for artifact in bundle.artifacts
        if isinstance(artifact, SkillArtifact)
    )


def _plan(install: Install, bundle: Bundle | None, *, replace: bool) -> LifecyclePreview:
    if bundle is None:
        return preview_removal(BUNDLE_ID, install.target, replace_modified=replace)
    rendered = _rendered(install, bundle)
    return preview(bundle, rendered, install.target, replace_modified=replace)


def _error(plan: LifecyclePreview) -> TargetError | None:
    return plan.error or next((item.error for item in plan.resources if item.error), None)


def _checked_plan(install: Install, bundle: Bundle | None) -> LifecyclePreview:
    plan = _plan(install, bundle, replace=False)
    error = _error(plan)
    if error is not None and error.code is ErrorCode.MODIFIED:
        # Decided on the snapshot in the plan, because applying a plan fails if that has changed.
        replacing = _plan(install, bundle, replace=True)
        if replacing.applicable and not any(item.before.nodes for item in replacing.resources):
            return replacing
    return plan


def _text(error: TargetError) -> str:
    known = error.path is None or str(error.path) in error.message
    return error.message if known else f"{error.message}: {error.path}"


def _refusal(error: TargetError, install: Install) -> str:
    match error.code:
        case ErrorCode.CONFLICT:
            return (
                f"{install.skill} exists and callboard-skill did not install it; it stays as it "
                "is. Move it away or choose another folder"
            )
        case ErrorCode.MODIFIED:
            return (
                f"{install.skill} was edited; it stays as it is. Move it away to keep your "
                "version, then run this again"
            )
        case _:
            return _text(error)


def _problem(result: InstallationResult) -> str:
    errors = [result.error, *(item.error for item in result.resources)]
    problems = list(dict.fromkeys(_text(error) for error in errors if error is not None))
    if problems or result.status in {OperationStatus.APPLIED, OperationStatus.UNCHANGED}:
        return "; ".join(problems)
    return f"flyrail reported '{result.status}'"


def _interrupted(observation: InstallationObservation) -> bool:
    return observation.pending or any(item.recovery_paths for item in observation.resources)


def _require_finished(
    install: Install, result: InstallationResult, after: InstallationObservation
) -> None:
    leftovers = [
        *(path for item in result.resources for path in item.recovery_paths),
        *(path for item in after.resources for path in item.recovery_paths),
    ]
    problem = _problem(result) or (_text(after.error) if after.error else "")
    if leftovers:
        kept = ", ".join(str(path) for path in dict.fromkeys(leftovers))
        raise SkillError(
            f"{problem or 'recovery is incomplete'}. The change to {install.skill} is unfinished. "
            f"Do not delete its records in {install.store.location} or its working files in "
            f"{kept}. Restore any missing permission. If you changed the skill since, move your "
            "version to another place; that may not be enough. Then run update or remove again"
        )
    if problem:
        raise SkillError(problem)


def _recover(install: Install) -> None:
    if _interrupted(install.observe()):
        result = recover_installation(BUNDLE_ID, install.target, lock_timeout=LOCK_TIMEOUT)
        _require_finished(install, result, install.observe())


def _change(install: Install, bundle: Bundle | None) -> OperationStatus:
    store = install.store
    with store.lock(FOLDER, LOCK_TIMEOUT):
        _recover(install)
        plan = _checked_plan(install, bundle)
        error = _error(plan)
        if error is not None:
            raise SkillError(_refusal(error, install))
        before = store.read(FOLDER)
        store.write(FOLDER, str(install.folder).encode(), expected=before)
        result = apply_preview(plan, lock_timeout=LOCK_TIMEOUT)
        after = install.observe()
        if after.error is None and not after.resources:
            store.delete(FOLDER, expected=str(install.folder).encode())
        _require_finished(install, result, after)
        return result.status


def put(install: Install, bundle: Bundle) -> OperationStatus:
    return _change(install, bundle)


def take_away(install: Install) -> None:
    _change(install, None)


def state(observation: InstallationObservation, bundle: Bundle | None) -> str:
    error = observation.error or next(
        (item.error for item in observation.resources if item.error), None
    )
    if _interrupted(observation):
        return "interrupted; run update or remove"
    if error is not None:
        return f"unreadable: {_text(error)}"
    if not observation.is_current:
        return "edited or missing"
    if bundle is None:
        return "installed; no callboard package to compare with"
    if (observation.version, observation.bundle_digest) == (bundle.version, bundle.content_digest):
        return "current"
    return f"differs from callboard {bundle.version}; run update"
