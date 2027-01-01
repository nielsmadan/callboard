import hashlib
import json
import re
import sys
from collections.abc import Callable, Mapping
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
    LoadoutDestination,
    LoadoutPreview,
    OperationStatus,
    Platform,
    RenderedArtifact,
    RenderedBundle,
    ResourceAuthority,
    ResourceKind,
    ResourcePlan,
    SkillArtifact,
    TargetError,
    apply_loadout,
    apply_preview,
    inspect_installation,
    preview,
    preview_loadout,
    preview_loadout_removal,
    preview_removal,
    recover_installation,
)

from callboard_skill.loadout import Registration, decode, encode, home_folder, reselect
from callboard_skill.profiles import other_copy
from callboard_skill.source import BUNDLE_ID, SKILL, SkillError

LOCK_TIMEOUT = 5.0
FOLDER = "folder"
LOADOUT = "loadout"
ENTRY = f"[skills.{SKILL}]"
STORE_NAME = re.compile("[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class Install:
    folder: Path
    store: DirectoryStore
    registration: Registration | None = None

    @property
    def record(self) -> tuple[str, bytes]:
        if self.registration is None:
            return FOLDER, str(self.folder).encode()
        return LOADOUT, encode(self.registration)

    @property
    def skill(self) -> Path:
        return self.folder / SKILL

    @property
    def target(self) -> InstallationTarget:
        if self.registration is not None:
            return self.registration.location.installation(self.store)
        return InstallationTarget(self.store, (("destination", str(self.skill)),))

    def observe(self) -> InstallationObservation:
        return inspect_installation(BUNDLE_ID, self.target)


def _name(folder: Path) -> str:
    return hashlib.sha256(str(folder).encode()).hexdigest()


def _loadout_name(registration: Registration) -> str:
    context = registration.location
    parts = [str(context.root), context.profile, context.source_name, str(context.source_path)]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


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
    return _unclaimed(state, Install(folder, DirectoryStore(state / _name(folder))))


def _in_loadout(registration: Registration, store: DirectoryStore) -> Install:
    return Install(_physical(registration.location.source_path / "skills"), store, registration)


def chosen_source(state: Path, registration: Registration) -> Install:
    store = DirectoryStore(state / _loadout_name(registration))
    return _unclaimed(state, _in_loadout(registration, store))


def _unclaimed(state: Path, install: Install) -> Install:
    for other in recorded(state)[0]:
        if other.folder == install.folder and other.store.location != install.store.location:
            how = other.registration or "a plain skills folder"
            raise SkillError(f"{install.folder} is already in use through {how}; remove that first")
    return install


def _read(store: DirectoryStore) -> tuple[str, Install] | None:
    if (folder := store.read(FOLDER)) is not None:
        path = Path(folder.decode())
        return _name(path), Install(path, store)
    if (data := store.read(LOADOUT)) is not None:
        registration = decode(data)
        return _loadout_name(registration), _in_loadout(registration, store)
    return None


def recorded(state: Path) -> tuple[list[Install], list[str]]:
    installs: list[Install] = []
    problems: list[str] = []
    for path in sorted(state.iterdir()) if state.exists() else ():
        if STORE_NAME.fullmatch(path.name) is None:
            continue
        store = DirectoryStore(path)
        try:
            found = _read(store)
        except (OSError, ValueError) as error:
            problems.append(f"cannot read the record {path}: {error}")
            continue
        if found is not None and found[0] == path.name:
            installs.append(found[1])
    return sorted(installs, key=lambda install: str(install.folder)), problems


def find(state: Path, path: Path) -> Install:
    wanted = _expanded(path)
    for folder in dict.fromkeys((_physical(wanted), wanted)):
        store = DirectoryStore(state / _name(folder))
        if store.read(FOLDER) is not None:
            return Install(folder, store)
        for install in recorded(state)[0]:
            if install.registration is not None and install.folder == folder:
                return install
    raise SkillError(f"nothing installed in {wanted}; see callboard-skill status")


def _rendered(install: Install, bundle: Bundle) -> RenderedBundle:
    return RenderedBundle(
        RenderedArtifact(artifact.id, Family.SKILLS, install.skill, artifact.content)
        for artifact in bundle.artifacts
        if isinstance(artifact, SkillArtifact)
    )


def _platform() -> Platform:
    return Platform.MACOS if sys.platform == "darwin" else Platform.LINUX


Plan = LifecyclePreview | LoadoutPreview


def _plan(
    install: Install,
    bundle: Bundle | None,
    *,
    replace: bool,
    destination: LoadoutDestination | None = None,
) -> Plan:
    registration = install.registration
    if bundle is None and registration is not None:
        return preview_loadout_removal(
            BUNDLE_ID, registration.location, install.store, replace_modified=replace
        )
    if bundle is None:
        return preview_removal(BUNDLE_ID, install.target, replace_modified=replace)
    if destination is not None:
        return preview_loadout(
            bundle, destination, install.store, platform=_platform(), replace_modified=replace
        )
    rendered = _rendered(install, bundle)
    return preview(bundle, rendered, install.target, replace_modified=replace)


def _lifecycle(plan: Plan) -> LifecyclePreview:
    return plan.lifecycle if isinstance(plan, LoadoutPreview) else plan


def _errors(plan: Plan) -> list[tuple[ResourcePlan, TargetError]]:
    return [(item, item.error) for item in _lifecycle(plan).resources if item.error is not None]


def _has_skill(item: ResourcePlan) -> bool:
    names = {node.path for node in item.before.nodes}
    return SKILL in names if item.resource.kind is ResourceKind.SKILL_CONTAINER else bool(names)


def _only_the_skill_is_gone(plan: Plan, replacing: Plan) -> bool:
    intact = [item.before for item in _lifecycle(plan).resources if item.error is None]
    return all(
        item.before in intact
        if item.resource.kind is ResourceKind.DOCUMENT
        else not _has_skill(item)
        for item in _lifecycle(replacing).resources
    )


def _checked_plan(
    install: Install, bundle: Bundle | None, destination: LoadoutDestination | None
) -> Plan:
    plan = _plan(install, bundle, replace=False, destination=destination)
    if any(error.code is ErrorCode.MODIFIED for _, error in _errors(plan)):
        # Decided on the snapshots in the plans, because applying one fails if they have changed.
        replacing = _plan(install, bundle, replace=True, destination=destination)
        if replacing.applicable and _only_the_skill_is_gone(plan, replacing):
            return replacing
    return plan


def _text(error: TargetError) -> str:
    known = error.path is None or str(error.path) in error.message
    return error.message if known else f"{error.message}: {error.path}"


def _entry_refusal(install: Install, item: ResourcePlan) -> str:
    installed = decode(install.store.read(LOADOUT) or b"")
    names = ", ".join(f'"{name}"' for name in installed.harnesses)
    where = f"{ENTRY} in {item.resource.destination}"
    lines = f"exactly `harnesses = [{names}]` and `render = false`"
    if not item.before.nodes:
        return (
            f"{where} is gone. If you moved the Loadout folder, move it back to "
            f"{installed.location.root} and run remove. Otherwise put the entry back with "
            f"{lines}, then run this again"
        )
    return (
        f"{where} was edited or removed; the file stays as it is. Make the entry hold {lines}, "
        "then run this again"
    )


def _refusal(install: Install, item: ResourcePlan, error: TargetError) -> str:
    entry = item.resource.kind is ResourceKind.DOCUMENT
    where = f"{ENTRY} in {item.resource.destination}" if entry else str(install.skill)
    match error.code:
        case ErrorCode.CONFLICT:
            other = "" if install.registration else " or choose another folder"
            return (
                f"{where} exists and callboard-skill did not install it; it stays as it is. "
                f"Move it away{other}"
            )
        case ErrorCode.MODIFIED if entry:
            return _entry_refusal(install, item)
        case ErrorCode.MODIFIED:
            return (
                f"{where} was edited; it stays as it is. Move it away to keep your "
                "version, then run this again"
            )
        case _:
            return _text(error)


def _require_applicable(install: Install, plan: Plan) -> None:
    diagnostic = plan.diagnostic if isinstance(plan, LoadoutPreview) else None
    if diagnostic is not None and diagnostic.code == "shared-scope":
        raise SkillError(
            f"{ENTRY} in {diagnostic.path} belongs to a profile that yours extends; "
            "it stays as it is"
        )
    general = _lifecycle(plan).error
    if general is not None:
        raise SkillError(_text(general))
    problems = _errors(plan)
    told = [
        (item, error)
        for item, error in problems
        if item.resource.kind is ResourceKind.DOCUMENT
        or error.code is not ErrorCode.MODIFIED
        or _has_skill(item)
    ]
    if problems:
        raise SkillError("; ".join(_refusal(install, *problem) for problem in told or problems))


def _writes(item: ResourcePlan) -> bool:
    before, after = (
        {node.path: (node.data, node.mode) for node in revision.nodes}
        for revision in (item.before, item.after)
    )
    return before != after


def _impact(install: Install, plan: Plan) -> str:
    verb = "remove" if _lifecycle(plan).bundle is None else "write"
    lines = [
        f"  {verb} {ENTRY} in {item.resource.destination}"
        if item.resource.kind is ResourceKind.DOCUMENT
        else f"  {verb} {install.skill}"
        for item in _lifecycle(plan).resources
        if _writes(item)
    ]
    if not lines:
        return ""
    if isinstance(plan, LoadoutPreview):
        held = any(
            _has_skill(item)
            for item in _lifecycle(plan).resources
            if item.resource.kind is not ResourceKind.DOCUMENT
        )
        moved = (
            f"{install.skill} is not there. If you moved it, delete that copy before you sync, "
            "or every harness that uses its source gets it"
        )
        notes = [moved] if verb == "remove" and not held else []
        return "\n".join([f"{install.registration}:", *lines, *notes, plan.scope_notice])
    return "\n".join(lines)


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
    if problem and after.pending and install.registration is not None:
        raise SkillError(
            f"{problem}. The change to {install.registration} is unfinished. Fix the cause, then "
            "run update or remove before you sync Loadout"
        )
    if problem:
        raise SkillError(problem)


def _recover(install: Install) -> None:
    if _interrupted(install.observe()):
        result = recover_installation(BUNDLE_ID, install.target, lock_timeout=LOCK_TIMEOUT)
        _require_finished(install, result, install.observe())


def _destination(
    install: Install, bundle: Bundle | None, env: Mapping[str, str]
) -> LoadoutDestination | None:
    if bundle is None or install.registration is None:
        return None
    return reselect(env, install.registration)


def _keep_other_copies_limited(install: Install, plan: Plan, env: Mapping[str, str]) -> None:
    if install.registration is None or _lifecycle(plan).bundle is not None:
        return
    for item in _lifecycle(plan).resources:
        if item.resource.kind is not ResourceKind.DOCUMENT:
            continue
        manifest = item.resource.destination
        copy = other_copy(manifest, install.folder, home_folder(env))
        if copy is not None:
            raise SkillError(
                f"{copy} still gets its harnesses from {ENTRY} in {manifest}; without that entry "
                f"every harness would get it. Nothing was changed. If you moved {install.skill} "
                "there, move it back and restore the source's path, then run remove again. "
                "Otherwise move that copy away first"
            )


def _prepared(install: Install, bundle: Bundle | None, env: Mapping[str, str]) -> Plan:
    plan = _checked_plan(install, bundle, _destination(install, bundle, env))
    _require_applicable(install, plan)
    _keep_other_copies_limited(install, plan, env)
    return plan


def _applied(plan: Plan) -> InstallationResult:
    if isinstance(plan, LoadoutPreview):
        return apply_loadout(plan, lock_timeout=LOCK_TIMEOUT).lifecycle
    return apply_preview(plan, lock_timeout=LOCK_TIMEOUT)


def change(
    install: Install, bundle: Bundle | None, env: Mapping[str, str], announce: Callable[[str], None]
) -> OperationStatus:
    store = install.store
    with store.lock(FOLDER, LOCK_TIMEOUT):
        _recover(install)
        plan = _prepared(install, bundle, env)
        impact = _impact(install, plan)
        if impact and install.registration is not None:
            announce(impact)
        key, record = install.record
        earlier = store.read(key)
        store.write(key, record, expected=earlier)
        result = _applied(plan)
        after = install.observe()
        if after.error is None and not after.resources:
            store.delete(key, expected=record)
        elif earlier is not None and result.status is OperationStatus.FAILED and not after.pending:
            store.write(key, earlier, expected=record)
        _require_finished(install, result, after)
        return result.status


def planned(install: Install, bundle: Bundle | None, env: Mapping[str, str]) -> str:
    if _interrupted(install.observe()):
        raise SkillError(
            f"an earlier change to {install.skill} is unfinished; a dry run cannot look past it. "
            "Run update or remove"
        )
    return _impact(install, _prepared(install, bundle, env))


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
