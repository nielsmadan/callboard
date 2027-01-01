import ast
import os
import shutil
import sys
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import flyrail
import pytest

import callboard_skill
from callboard_skill import installs
from callboard_skill.cli import main
from callboard_skill.source import packaged_skill
from helpers import Result

SKILL = b"---\nname: callboard\ndescription: Message other agents\n---\nfirst\n"
CHANGED = SKILL.replace(b"first", b"second")
MANIFEST = """# kept
[[source]]
name = "local"
path = "."

[claude]
instructions = ["callboard"]
[codex]
"""
LOADOUT_INSTALL = ("install", "--loadout", "local", "--harness", "claude")
Run = Callable[..., Result]


class Site:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.publish("1.0", SKILL)

    def publish(self, version: str, skill: bytes) -> None:
        for old in self.path.glob("callboard-*.dist-info"):
            shutil.rmtree(old)
        info = self.path / f"callboard-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.4\nName: callboard\nVersion: {version}\n"
        )
        folder = self.path / "callboard" / "_skills" / "callboard"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_bytes(skill)


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path / "site-packages")


@pytest.fixture
def run(site: Site, capsys: pytest.CaptureFixture[str]) -> Run:
    def call(*argv: str | Path) -> Result:
        words = [str(word) for word in argv]
        if words[0] != "remove":
            words += ["--site-packages", str(site.path)]
        code = main(words)
        out, err = capsys.readouterr()
        return Result(code, out, err)

    return call


@pytest.fixture
def skills(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".claude" / "skills"


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _state(run: Run) -> str:
    (line,) = run("status").out.splitlines()
    return line.split("  ")[2]


def test_the_integration_uses_only_public_flyrail_names() -> None:
    root = Path(callboard_skill.__file__).parent
    nodes = [node for path in root.glob("*.py") for node in ast.walk(ast.parse(path.read_text()))]
    plain = {alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names}
    sources = [node for node in nodes if isinstance(node, ast.ImportFrom)]
    names = {alias.name for node in sources if node.module == "flyrail" for alias in node.names}
    outside = {
        module
        for module in {*plain, *(node.module or "" for node in sources)}
        if module.split(".")[0] not in sys.stdlib_module_names | {"callboard_skill"}
    }
    assert outside == {"flyrail"}
    assert names <= set(flyrail.__all__)


def test_status_on_a_fresh_home_writes_nothing(run: Run, tmp_path: Path) -> None:
    result = run("status")
    assert (result.code, result.out) == (0, "nothing installed\n")
    assert not (tmp_path / "data-home").exists()


def test_a_folder_install_copies_the_packaged_bytes(run: Run, skills: Path) -> None:
    result = run("install", skills)
    assert result.code == 0, result.err
    assert _files(skills) == {"callboard/SKILL.md": SKILL}
    assert _state(run) == "current"


def test_installing_again_reports_that_it_is_current(run: Run, skills: Path) -> None:
    run("install", skills)
    assert run("install", skills).out.startswith("already current: callboard 1.0 skill")


@pytest.mark.parametrize("version", ["1.0", "2.0"], ids=["same version", "new version"])
def test_update_brings_changed_bytes(run: Run, site: Site, skills: Path, version: str) -> None:
    run("install", skills)
    site.publish(version, CHANGED)
    assert _state(run) == f"differs from callboard {version}; run update"
    assert run("update", skills).code == 0
    assert _files(skills) == {"callboard/SKILL.md": CHANGED}
    assert _state(run) == "current"


@pytest.mark.parametrize("content", [SKILL, b"adapted\n"], ids=["identical", "adapted"])
def test_an_unowned_copy_is_refused(run: Run, skills: Path, content: bytes) -> None:
    (skills / "callboard").mkdir(parents=True)
    (skills / "callboard" / "SKILL.md").write_bytes(content)
    result = run("install", skills)
    assert result.code == 1
    assert "callboard-skill did not install it" in result.err
    assert _files(skills) == {"callboard/SKILL.md": content}
    assert run("status").out == "nothing installed\n"


@pytest.mark.parametrize("command", ["install", "update", "remove"])
def test_an_edited_copy_is_kept(run: Run, site: Site, skills: Path, command: str) -> None:
    run("install", skills)
    (skills / "callboard" / "SKILL.md").write_bytes(b"mine\n")
    site.publish("2.0", CHANGED)
    result = run(command, skills)
    assert result.code == 1
    assert "was edited; it stays as it is" in result.err
    assert _files(skills) == {"callboard/SKILL.md": b"mine\n"}
    assert _state(run) == "edited or missing"


def test_a_file_added_to_the_skill_blocks_removal(run: Run, skills: Path) -> None:
    run("install", skills)
    (skills / "callboard" / "notes.md").write_bytes(b"mine\n")
    assert run("remove", skills).code == 1
    assert _files(skills) == {"callboard/SKILL.md": SKILL, "callboard/notes.md": b"mine\n"}


def test_update_works_after_the_edited_folder_is_moved_away(run: Run, skills: Path) -> None:
    run("install", skills)
    (skills / "callboard" / "SKILL.md").write_bytes(b"mine\n")
    (skills / "callboard").rename(skills / "my-callboard")
    assert run("update", skills).code == 0
    assert _files(skills) == {"callboard/SKILL.md": SKILL, "my-callboard/SKILL.md": b"mine\n"}


@pytest.mark.parametrize("command", ["update", "remove"])
def test_an_edited_copy_that_comes_back_during_the_change_is_kept(
    run: Run, site: Site, skills: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    run("install", skills)
    (skills / "callboard" / "SKILL.md").write_bytes(b"mine\n")
    (skills / "callboard").rename(skills / "aside")
    site.publish("2.0", CHANGED)

    def apply_after_it_came_back(
        plan: flyrail.LifecyclePreview, *, lock_timeout: float
    ) -> flyrail.InstallationResult:
        assert plan.replace_modified
        (skills / "aside").rename(skills / "callboard")
        return flyrail.apply_preview(plan, lock_timeout=lock_timeout)

    monkeypatch.setattr("callboard_skill.installs.apply_preview", apply_after_it_came_back)
    assert run(command, skills).code == 1
    assert _files(skills) == {"callboard/SKILL.md": b"mine\n"}


@pytest.mark.parametrize("command", ["update", "remove"])
def test_an_edited_copy_moved_away_after_the_check_is_not_replaced(
    run: Run, skills: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    run("install", skills)
    (skills / "callboard" / "SKILL.md").write_bytes(b"mine\n")
    observed = installs._plan

    def plan_then_move(
        install: installs.Install,
        bundle: flyrail.Bundle | None,
        *,
        replace: bool,
        destination: flyrail.LoadoutDestination | None,
    ) -> installs.Plan:
        plan = observed(install, bundle, replace=replace, destination=destination)
        if replace:
            (skills / "callboard").rename(skills / "aside")
        return plan

    monkeypatch.setattr("callboard_skill.installs._plan", plan_then_move)
    assert run(command, skills).code == 1
    assert _files(skills) == {"aside/SKILL.md": b"mine\n"}


@pytest.mark.parametrize("locked", [".", "callboard"], ids=["skills folder", "skill"])
def test_an_unreadable_skill_is_not_taken_for_a_missing_one(
    run: Run, skills: Path, locked: str
) -> None:
    run("install", skills)
    (skills / "callboard" / "SKILL.md").write_bytes(b"mine\n")
    (skills / locked).chmod(0)
    result = run("remove", skills)
    (skills / locked).chmod(0o700)
    assert result.code == 1
    assert "[Errno 13]" in result.err
    assert _files(skills) == {"callboard/SKILL.md": b"mine\n"}


def test_remove_works_after_the_folder_is_gone(run: Run, skills: Path) -> None:
    run("install", skills)
    shutil.rmtree(skills)
    assert run("remove", skills).code == 0
    assert run("status").out == "nothing installed\n"


def test_other_skills_are_not_even_rewritten(
    run: Run, site: Site, skills: Path, tmp_path: Path
) -> None:
    other = skills / "other" / "SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"other\n")
    linked = tmp_path / "linked"
    linked.mkdir()
    (skills / "linked").symlink_to(linked)
    before = other.stat()
    run("install", skills)
    site.publish("2.0", CHANGED)
    assert run("update", skills).code == 0
    assert run("remove", skills).code == 0
    after = other.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert sorted(path.name for path in skills.iterdir()) == ["linked", "other"]


def test_remove_needs_no_callboard(run: Run, site: Site, skills: Path) -> None:
    run("install", skills)
    shutil.rmtree(site.path)
    assert run("remove", skills).code == 0
    assert _files(skills) == {}


@pytest.mark.parametrize("installed_first", [True, False], ids=["installed", "not installed"])
def test_naming_the_skill_instead_of_its_parent_does_no_harm(
    run: Run, skills: Path, installed_first: bool
) -> None:
    if installed_first:
        run("install", skills)
    result = run("install", skills / "callboard")
    assert result.code == 1
    assert "name the folder that holds the skills" in result.err
    assert run("install", skills).code == 0
    assert _state(run) == "current"


@pytest.mark.parametrize("inside", ["sub", "sub/deeper"])
def test_a_folder_inside_the_installed_skill_is_refused(
    run: Run, skills: Path, inside: str
) -> None:
    run("install", skills)
    result = run("install", skills / "callboard" / inside)
    assert result.code == 1
    assert "belongs to a skill" in result.err
    assert _state(run) == "current"


def test_a_repository_that_is_a_skill_can_have_a_skills_folder(run: Run, tmp_path: Path) -> None:
    (tmp_path / "SKILL.md").write_bytes(b"other\n")
    assert run("install", tmp_path / ".claude" / "skills").code == 0


@pytest.mark.parametrize("inside", [".", "deeper"], ids=["itself", "inside"])
def test_the_folder_with_the_records_is_refused(run: Run, tmp_path: Path, inside: str) -> None:
    result = run("install", tmp_path / "data-home" / "callboard-skill" / inside)
    assert result.code == 1
    assert "keeps its records" in result.err
    assert not (tmp_path / "data-home").exists()


def test_foreign_folders_beside_the_records_are_ignored(
    run: Run, skills: Path, tmp_path: Path
) -> None:
    run("install", skills)
    state = tmp_path / "data-home" / "callboard-skill"
    (state / "notes").mkdir(mode=0o755)
    (store,) = [path for path in state.iterdir() if path.name != "notes"]
    shutil.copytree(store, state / ("0" * 64))
    assert _state(run) == "current"
    assert run("remove", skills).code == 0


def test_one_unreadable_record_does_not_stop_the_others(
    run: Run, skills: Path, tmp_path: Path
) -> None:
    run("install", skills)
    broken = tmp_path / "data-home" / "callboard-skill" / ("0" * 64)
    broken.mkdir()
    broken.chmod(0o755)
    result = run("status")
    assert result.code == 1
    assert result.out == f"{skills}  1.0  current\n"
    assert f"cannot read the record {broken}" in result.err
    assert run("remove", skills).code == 0


def test_a_garbled_record_does_not_stop_the_others(run: Run, skills: Path, tmp_path: Path) -> None:
    run("install", skills)
    broken = installs.chosen(tmp_path / "data-home" / "callboard-skill", tmp_path).store
    broken.write("folder", b"\xff", expected=None)
    result = run("status")
    assert result.code == 1
    assert result.out == f"{skills}  1.0  current\n"
    assert "cannot read the record" in result.err


def test_a_new_install_behind_a_link_wins_over_the_old_record(
    run: Run, skills: Path, tmp_path: Path
) -> None:
    run("install", skills)
    moved = tmp_path / "moved"
    skills.rename(moved)
    skills.symlink_to(moved)
    (moved / "callboard").rename(tmp_path / "old")
    assert run("install", skills).code == 0
    assert run("update", skills).code == 0
    assert run("remove", skills).code == 0
    assert _files(moved) == {}


def test_an_unknown_user_in_the_path_is_an_error(run: Run) -> None:
    result = run("install", "~no-such-user/skills")
    assert result.code == 1
    assert result.err.startswith("callboard-skill: ~no-such-user/skills: ")


def test_another_spelling_of_the_folder_is_the_same_install(run: Run, tmp_path: Path) -> None:
    (tmp_path / "Skills").mkdir()
    if not (tmp_path / "skills").exists():
        pytest.skip("the file system tells upper from lower case")
    assert run("install", tmp_path / "skills").code == 0
    assert run("install", tmp_path / "Skills").out.startswith("already current")
    assert run("remove", tmp_path / "SKILLS").code == 0


def test_a_parent_of_a_used_folder_does_not_block_it(run: Run, skills: Path) -> None:
    run("install", skills)
    assert run("install", skills.parent).code == 0
    assert run("remove", skills.parent).code == 0
    assert run("update", skills).code == 0
    assert _state(run) == "current"


def test_a_folder_reached_through_a_link_is_the_same_install(
    run: Run, skills: Path, tmp_path: Path
) -> None:
    skills.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(skills)
    assert run("install", link).code == 0
    assert _state(run) == "current"
    assert run("remove", link).code == 0


def test_each_folder_updates_on_its_own(run: Run, site: Site, skills: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-skills"
    run("install", skills)
    run("install", other)
    site.publish("2.0", CHANGED)
    assert run("update", other).code == 0
    assert _files(skills) == {"callboard/SKILL.md": SKILL}
    assert _files(other) == {"callboard/SKILL.md": CHANGED}
    assert run("status").code == 1


def test_a_linked_skill_is_refused(run: Run, skills: Path, tmp_path: Path) -> None:
    source = tmp_path / "checkout"
    source.mkdir()
    skills.mkdir(parents=True)
    (skills / "callboard").symlink_to(source)
    assert run("install", skills).code == 1
    assert (skills / "callboard").is_symlink()


def test_a_failed_first_install_can_be_removed(run: Run, tmp_path: Path) -> None:
    folder = tmp_path / "locked"
    folder.mkdir()
    folder.chmod(0o500)
    result = run("install", folder)
    folder.chmod(0o700)
    assert result.code == 1
    assert "Permission denied" in result.err
    assert _state(run) == "interrupted; run update or remove"
    assert run("remove", folder).code == 0
    assert run("status").out == "nothing installed\n"


def test_an_unknown_path_cannot_be_removed(run: Run, skills: Path) -> None:
    result = run("remove", skills)
    assert (result.code, result.err) == (
        1,
        f"callboard-skill: nothing installed in {skills}; see callboard-skill status\n",
    )


def test_an_environment_without_callboard_is_an_error(run: Run, site: Site, skills: Path) -> None:
    shutil.rmtree(site.path)
    result = run("install", skills)
    assert result.code == 1
    assert f"no callboard package in {site.path}" in result.err


def test_a_callboard_without_the_skill_is_an_error(run: Run, site: Site, skills: Path) -> None:
    shutil.rmtree(site.path / "callboard" / "_skills")
    result = run("install", skills)
    assert result.code == 1
    assert "callboard 1.0 has no bundled skill" in result.err


def test_two_callboards_on_the_import_path_are_ambiguous(
    tmp_path: Path,
    skills: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = [str(Site(tmp_path / name).path) for name in ("one", "two")]
    monkeypatch.setattr("sys.path", [*paths, *sys.path])
    assert main(["install", str(skills)]) == 1
    assert "more than one callboard package in this environment" in capsys.readouterr().err


def test_two_versions_in_one_folder_are_ambiguous(run: Run, site: Site, skills: Path) -> None:
    newer = Site(site.path.with_name("newer"))
    newer.publish("2.0", CHANGED)
    shutil.copytree(newer.path / "callboard-2.0.dist-info", site.path / "callboard-2.0.dist-info")
    result = run("install", skills)
    assert result.code == 1
    assert f"1.0 in {site.path}, 2.0 in {site.path}" in result.err
    assert not skills.exists()


def test_a_folder_listed_twice_on_the_import_path_counts_once(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.path", [str(site.path), str(site.path)])
    assert packaged_skill(None).version == "1.0"


def test_status_without_a_callboard_still_lists_the_installs(
    run: Run, site: Site, skills: Path
) -> None:
    run("install", skills)
    shutil.rmtree(site.path)
    result = run("status")
    assert result.code == 1
    assert result.out == f"{skills}  1.0  installed; no callboard package to compare with\n"
    assert f"no callboard package in {site.path}" in result.err


def test_a_relative_data_home_is_refused(
    run: Run, skills: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", "data")
    assert run("install", skills).err == (
        "callboard-skill: XDG_DATA_HOME must be an absolute path; got 'data'\n"
    )


def test_the_state_defaults_to_the_home_folder(
    run: Run, skills: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_DATA_HOME")
    assert run("install", skills).code == 0
    assert (tmp_path / "home" / ".local" / "share" / "callboard-skill").is_dir()


def test_a_change_waits_for_another_one_in_the_same_folder(
    run: Run, skills: Path, tmp_path: Path
) -> None:
    store = installs.chosen(tmp_path / "data-home" / "callboard-skill", skills).store
    with store.lock("folder", 0), pytest.MonkeyPatch.context() as patch:
        patch.setattr("callboard_skill.installs.LOCK_TIMEOUT", 0.0)
        result = run("install", skills)
    assert (result.code, result.err) == (
        1,
        "callboard-skill: another callboard-skill is changing this folder\n",
    )
    assert not skills.exists()


@pytest.mark.parametrize(
    "text",
    [
        None,
        b"",
        b"Metadata-Version: 2.4\nName: callboard\n\nVersion: 1.0\n",
        b"Name: callboard\nVersion:\n",
        b"Name: callboard\nVersion: \xff\n",
    ],
    ids=["no file", "empty file", "only in the text", "no value", "not text"],
)
def test_incomplete_metadata_is_an_error(
    run: Run, site: Site, skills: Path, text: bytes | None
) -> None:
    metadata = site.path / "callboard-1.0.dist-info" / "METADATA"
    metadata.unlink()
    if text is not None:
        metadata.write_bytes(text)
    result = run("install", skills)
    assert result.code == 1
    assert f"callboard's package metadata in {site.path}" in result.err


class _KilledError(BaseException):
    pass


@pytest.fixture
def killed_update(run: Run, site: Site, skills: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run("install", skills)
    site.publish("2.0", CHANGED)
    write = flyrail.DirectoryStore.write

    def die_once_the_files_changed(
        store: flyrail.DirectoryStore, key: str, data: bytes, *, expected: bytes | None
    ) -> bool:
        if _files(skills) == {"callboard/SKILL.md": CHANGED}:
            raise _KilledError
        return write(store, key, data, expected=expected)

    with monkeypatch.context() as patch:
        patch.setattr(flyrail.DirectoryStore, "write", die_once_the_files_changed)
        with pytest.raises(_KilledError):
            run("update", skills)
    assert _state(run) == "interrupted; run update or remove"


@pytest.mark.usefixtures("killed_update")
@pytest.mark.parametrize(
    ("command", "left"), [("update", {"callboard/SKILL.md": CHANGED}), ("remove", {})]
)
def test_a_killed_update_can_be_finished_or_undone(
    run: Run, skills: Path, command: str, left: dict[str, bytes]
) -> None:
    assert run(command, skills).code == 0
    assert _files(skills) == left


@pytest.mark.usefixtures("killed_update")
def test_an_edit_after_a_kill_is_kept(run: Run, skills: Path) -> None:
    (skills / "callboard" / "SKILL.md").write_bytes(b"mine\n")
    result = run("update", skills)
    assert result.code == 1
    assert "move your version to another place" in result.err
    (skills / "callboard").rename(skills / "mine")
    assert run("update", skills).code == 0
    assert _files(skills) == {"callboard/SKILL.md": CHANGED, "mine/SKILL.md": b"mine\n"}


@pytest.mark.usefixtures("killed_update")
@pytest.mark.parametrize("backup_left", [True, False], ids=["changed backup", "no backup"])
def test_a_failed_recovery_discards_nothing(
    run: Run, skills: Path, tmp_path: Path, backup_left: bool
) -> None:
    shutil.rmtree(skills / "callboard")
    (store,) = (tmp_path / "data-home" / "callboard-skill").iterdir()
    (backup,) = store.rglob("SKILL.md")
    if backup_left:
        backup.write_bytes(b"only copy\n")
    else:
        shutil.rmtree(backup.parent)
    before = _files(store)
    for command in ("update", "remove"):
        result = run(command, skills)
        assert result.code == 1
        assert f"Do not delete its records in {store}" in result.err
        assert f"its working files in {backup.parents[2]}." in result.err
    assert _files(store) == before
    assert _state(run) == "interrupted; run update or remove"


@pytest.mark.usefixtures("killed_update")
def test_a_recovery_without_permission_can_be_repeated(
    run: Run, skills: Path, tmp_path: Path
) -> None:
    (store,) = (tmp_path / "data-home" / "callboard-skill").iterdir()
    before = _files(store)
    skills.chmod(0o500)
    result = run("update", skills)
    skills.chmod(0o700)
    assert result.code == 1
    assert "Restore any missing permission" in result.err
    assert _files(store) == before
    assert run("update", skills).code == 0
    assert _state(run) == "current"


def test_a_recovery_that_leaves_paths_behind_is_not_a_success(
    run: Run, skills: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run("install", skills)
    install = installs.chosen(tmp_path / "data-home" / "callboard-skill", skills)
    leftover = tmp_path / "leftover"
    seen = install.observe()
    unfinished = replace(
        seen, resources=tuple(replace(item, recovery_paths=(leftover,)) for item in seen.resources)
    )
    monkeypatch.setattr(installs.Install, "observe", lambda _install: unfinished)
    result = run("remove", skills)
    assert result.code == 1
    assert f"its working files in {leftover}." in result.err
    assert _files(skills) == {"callboard/SKILL.md": SKILL}


@pytest.fixture
def loadout(tmp_path: Path) -> Path:
    source = tmp_path / "loadout"
    (source / "instructions").mkdir(parents=True)
    (source / "instructions" / "callboard.md").write_text("Local rules.\n")
    (source / "loadout.toml").write_text(MANIFEST)
    _register(tmp_path, source)
    return source


@pytest.fixture
def read_only(loadout: Path) -> Iterator[Path]:
    folder = loadout / "skills"
    folder.mkdir()
    folder.chmod(0o500)
    yield folder
    folder.chmod(0o700)


def _register(tmp_path: Path, source: Path, profile: str = "default") -> None:
    registry = tmp_path / "config-home" / "loadout" / "config.toml"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(f'source = "{source}"\nprofile = "{profile}"\n')


def _use_work_profile(tmp_path: Path, loadout: Path) -> None:
    (loadout / "work.toml").write_text('extends = "default"\n')
    _register(tmp_path, loadout, "work")


def _entry(loadout: Path) -> object:
    return tomllib.loads((loadout / "loadout.toml").read_text())["skills"]["callboard"]


def _edit(path: Path, old: str, new: str) -> str:
    before = path.read_text()
    edited = before.replace(old, new)
    assert edited != before
    path.write_text(edited)
    return edited


def _identity(path: Path) -> tuple[int, int]:
    seen = path.lstat()
    return seen.st_ino, seen.st_mtime_ns


def test_a_loadout_install_adds_the_skill_and_its_entry(run: Run, loadout: Path) -> None:
    result = run(*LOADOUT_INSTALL, "--harness", "codex")
    assert result.code == 0, result.err
    assert _entry(loadout) == {"harnesses": ["claude", "codex"], "render": False}
    assert (loadout / "loadout.toml").read_text().startswith(MANIFEST)
    assert _files(loadout)["skills/callboard/SKILL.md"] == SKILL
    assert result.out == (
        "Loadout source 'local', profile 'default', for claude, codex:\n"
        f"  write [skills.callboard] in {loadout}/loadout.toml\n"
        f"  write {loadout}/skills/callboard\n"
        "Other profiles and projects using this source may also receive its content.\n"
        f"installed: callboard 1.0 skill at {loadout}/skills/callboard\n"
        "next: run `loadout sync --global`; your agents see the change only after that\n"
    )


def test_status_names_the_loadout_source(run: Run, loadout: Path) -> None:
    run(*LOADOUT_INSTALL)
    assert run("status").out == (
        f"{loadout}/skills  1.0  current  (Loadout source 'local', profile 'default', for claude)\n"
    )


def test_a_loadout_update_brings_changed_bytes_under_the_same_version(
    run: Run, site: Site, loadout: Path
) -> None:
    run("install", "--loadout", "local", "--harness", "codex")
    site.publish("1.0", CHANGED)
    assert _state(run) == "differs from callboard 1.0; run update"
    result = run("update", loadout / "skills")
    assert result.code == 0, result.err
    assert _files(loadout)["skills/callboard/SKILL.md"] == CHANGED
    assert _entry(loadout) == {"harnesses": ["codex"], "render": False}
    assert _state(run) == "current"
    assert [line for line in result.out.splitlines() if line.startswith("  write")] == [
        f"  write {loadout}/skills/callboard"
    ]


def test_installing_again_can_change_the_harnesses(run: Run, loadout: Path) -> None:
    run(*LOADOUT_INSTALL)
    result = run("install", "--loadout", "local", "--harness", "codex")
    assert result.code == 0, result.err
    assert _entry(loadout) == {"harnesses": ["codex"], "render": False}
    assert "for codex" in run("status").out


def test_a_refused_change_of_harnesses_names_the_installed_ones(run: Run, loadout: Path) -> None:
    run(*LOADOUT_INSTALL)
    _edit(loadout / "loadout.toml", "render = false", "render = true")
    result = run("install", "--loadout", "local", "--harness", "codex")
    assert result.code == 1
    assert 'exactly `harnesses = ["claude"]` and `render = false`' in result.err
    assert "for claude" in run("status").out


def test_a_change_of_harnesses_that_fails_is_not_recorded(
    run: Run, loadout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(*LOADOUT_INSTALL)

    def apply_after_an_edit(
        plan: flyrail.LoadoutPreview, *, lock_timeout: float
    ) -> flyrail.LoadoutResult:
        _edit(loadout / "loadout.toml", "# kept", "# edited")
        return flyrail.apply_loadout(plan, lock_timeout=lock_timeout)

    monkeypatch.setattr("callboard_skill.installs.apply_loadout", apply_after_an_edit)
    assert run("install", "--loadout", "local", "--harness", "codex").code == 1
    assert _entry(loadout) == {"harnesses": ["claude"], "render": False}
    assert "for claude" in run("status").out


@pytest.mark.parametrize("source", [".", "sources/local"], ids=["root", "subfolder"])
def test_an_install_whose_loadout_folder_moved_can_be_removed_after_moving_it_back(
    run: Run, loadout: Path, tmp_path: Path, source: str
) -> None:
    (loadout / source).mkdir(parents=True, exist_ok=True)
    manifest = MANIFEST.replace('path = "."', f'path = "{source}"')
    (loadout / "loadout.toml").write_text(manifest)
    skills = loadout / source / "skills"
    assert run(*LOADOUT_INSTALL).code == 0
    moved = loadout.rename(tmp_path / "moved")
    _register(tmp_path, moved)
    result = run("remove", skills)
    assert result.code == 1
    assert f"move it back to {loadout} and run remove" in result.err
    moved.rename(loadout)
    assert run("remove", skills).code == 0
    assert (loadout / "loadout.toml").read_text() == manifest


def test_an_install_whose_source_was_deleted_can_be_removed_from_its_entry(
    run: Run, loadout: Path
) -> None:
    run(*LOADOUT_INSTALL)
    shutil.rmtree(loadout)
    result = run("remove", loadout / "skills")
    assert result.code == 1
    loadout.mkdir()
    keys = [part for part in result.err.split("`") if " = " in part]
    (loadout / "loadout.toml").write_text("\n".join(["[skills.callboard]", *keys, ""]))
    assert run("remove", loadout / "skills").code == 0
    assert run("status").out == "nothing installed\n"


def test_a_loadout_removal_needs_neither_the_registration_nor_callboard(
    run: Run, site: Site, loadout: Path, tmp_path: Path
) -> None:
    before = _files(loadout)
    run(*LOADOUT_INSTALL)
    shutil.rmtree(tmp_path / "config-home")
    shutil.rmtree(site.path)
    result = run("remove", loadout / "skills")
    assert result.code == 0, result.err
    assert "loadout sync --global" in result.out
    assert _files(loadout) == before
    assert run("status").out == "nothing installed\n"


def test_neighbors_in_a_loadout_source_are_not_even_rewritten(
    run: Run, site: Site, loadout: Path, tmp_path: Path
) -> None:
    other = loadout / "skills" / "other" / "SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"other\n")
    linked = tmp_path / "linked"
    linked.mkdir()
    link = loadout / "skills" / "linked"
    link.symlink_to(linked)
    kept = [other, other.parent, link, linked, loadout / "instructions" / "callboard.md"]
    before = [_identity(path) for path in kept]
    assert run(*LOADOUT_INSTALL).code == 0
    site.publish("1.0", CHANGED)
    assert run("update", loadout / "skills").code == 0
    assert run("remove", loadout / "skills").code == 0
    assert [_identity(path) for path in kept] == before


@pytest.mark.parametrize("command", ["install", "update", "remove"])
def test_an_edited_loadout_skill_is_kept(run: Run, site: Site, loadout: Path, command: str) -> None:
    run(*LOADOUT_INSTALL)
    (loadout / "skills" / "callboard" / "SKILL.md").write_bytes(b"mine\n")
    site.publish("2.0", CHANGED)
    before = _files(loadout)
    words = LOADOUT_INSTALL if command == "install" else (command, loadout / "skills")
    result = run(*words)
    assert result.code == 1
    assert f"{loadout}/skills/callboard was edited; it stays as it is" in result.err
    assert _files(loadout) == before


@pytest.mark.parametrize("command", ["update", "remove"])
@pytest.mark.parametrize("skill_left", [True, False], ids=["skill left", "skill gone"])
@pytest.mark.parametrize("entry_left", [True, False], ids=["entry changed", "entry gone"])
def test_an_edited_loadout_entry_is_kept_until_it_is_put_back(
    run: Run, site: Site, loadout: Path, command: str, skill_left: bool, entry_left: bool
) -> None:
    run(*LOADOUT_INSTALL)
    manifest = loadout / "loadout.toml"
    if entry_left:
        edited = _edit(manifest, 'harnesses = ["claude"]', 'harnesses = ["codex"]')
    else:
        manifest.write_text(edited := MANIFEST)
    if not skill_left:
        shutil.rmtree(loadout / "skills" / "callboard")
    site.publish("2.0", CHANGED)
    before = _files(loadout)
    result = run(command, loadout / "skills")
    assert result.code == 1
    assert f"[skills.callboard] in {manifest} was edited or removed" in result.err
    assert _files(loadout) == before
    keys = [part for part in result.err.split("`") if " = " in part]
    manifest.write_text(edited.split("[skills")[0] + "\n".join(["[skills.callboard]", *keys, ""]))
    assert run(command, loadout / "skills").code == 0


@pytest.mark.parametrize("command", ["update", "remove"])
def test_a_loadout_skill_that_was_moved_away_is_no_obstacle(
    run: Run, loadout: Path, command: str
) -> None:
    run(*LOADOUT_INSTALL)
    (loadout / "skills" / "callboard").rename(loadout / "mine")
    assert run(command, loadout / "skills").code == 0
    assert _files(loadout)["mine/SKILL.md"] == SKILL


@pytest.mark.parametrize("content", [SKILL, b"adapted\n"], ids=["identical", "adapted"])
def test_an_unowned_skill_in_the_loadout_source_is_refused(
    run: Run, loadout: Path, content: bytes
) -> None:
    (loadout / "skills" / "callboard").mkdir(parents=True)
    (loadout / "skills" / "callboard" / "SKILL.md").write_bytes(content)
    before = _files(loadout)
    result = run(*LOADOUT_INSTALL)
    assert result.code == 1
    assert "callboard-skill did not install it" in result.err
    assert _files(loadout) == before
    assert run("status").out == "nothing installed\n"


def test_an_unowned_loadout_entry_is_refused(run: Run, loadout: Path) -> None:
    manifest = loadout / "loadout.toml"
    manifest.write_text(MANIFEST + '[skills.callboard]\nharnesses = ["claude"]\n')
    before = _files(loadout)
    result = run(*LOADOUT_INSTALL)
    assert result.code == 1
    assert f"[skills.callboard] in {manifest} exists" in result.err
    assert _files(loadout) == before


@pytest.mark.parametrize("command", ["install", "update"])
def test_a_skill_in_another_participating_source_is_refused(
    run: Run, site: Site, loadout: Path, tmp_path: Path, command: str
) -> None:
    if command == "update":
        run(*LOADOUT_INSTALL)
        site.publish("2.0", CHANGED)
    team = tmp_path / "team" / "skills" / "callboard"
    team.mkdir(parents=True)
    (team / "SKILL.md").write_bytes(b"team\n")
    manifest = loadout / "loadout.toml"
    source = f'[[source]]\nname = "team"\npath = "{tmp_path}/team"\n'
    manifest.write_text(source + manifest.read_text())
    before = _files(tmp_path / "team") | _files(loadout)
    words = LOADOUT_INSTALL if command == "install" else (command, loadout / "skills")
    result = run(*words)
    assert result.code == 1
    assert "also resolves from team" in result.err
    assert _files(tmp_path / "team") | _files(loadout) == before


def test_an_entry_in_an_extended_profile_is_kept(run: Run, loadout: Path, tmp_path: Path) -> None:
    manifest = loadout / "loadout.toml"
    manifest.write_text(MANIFEST + '[skills.callboard]\nharnesses = ["claude"]\n')
    _use_work_profile(tmp_path, loadout)
    before = _files(loadout)
    result = run(*LOADOUT_INSTALL)
    assert result.code == 1
    assert f"[skills.callboard] in {manifest} belongs to a profile that yours extends" in result.err
    assert _files(loadout) == before


def test_a_changed_registration_blocks_the_update(
    run: Run, site: Site, loadout: Path, tmp_path: Path
) -> None:
    run(*LOADOUT_INSTALL)
    _use_work_profile(tmp_path, loadout)
    site.publish("2.0", CHANGED)
    result = run("update", loadout / "skills")
    assert result.code == 1
    assert "Loadout now uses profile 'work'" in result.err
    assert _files(loadout)["skills/callboard/SKILL.md"] == SKILL
    assert run("remove", loadout / "skills").code == 0


def test_a_second_profile_cannot_take_the_same_folder(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    run(*LOADOUT_INSTALL)
    shutil.rmtree(loadout / "skills" / "callboard")
    _use_work_profile(tmp_path, loadout)
    result = run(*LOADOUT_INSTALL)
    assert result.code == 1
    assert "is already in use through Loadout source 'local', profile 'default'" in result.err


@pytest.mark.parametrize("first", ["plain", "loadout"])
def test_a_folder_is_used_in_one_way_only(run: Run, loadout: Path, first: str) -> None:
    plain = ("install", loadout / "skills")
    order = [plain, LOADOUT_INSTALL] if first == "plain" else [LOADOUT_INSTALL, plain]
    assert run(*order[0]).code == 0
    before = _files(loadout)
    result = run(*order[1])
    assert result.code == 1
    assert "is already in use through" in result.err
    assert _files(loadout) == before


def test_a_partial_loadout_install_can_be_finished(
    run: Run, loadout: Path, read_only: Path
) -> None:
    result = run(*LOADOUT_INSTALL)
    assert result.code == 1
    assert f"write {loadout}/skills/callboard" in result.out
    assert "Permission denied" in result.err
    assert "run update or remove before you sync Loadout" in result.err
    assert _state(run) == "interrupted; run update or remove"
    read_only.chmod(0o700)
    assert run("update", loadout / "skills").code == 0
    assert _state(run) == "current"


def test_a_partial_loadout_install_can_be_removed(run: Run, loadout: Path, read_only: Path) -> None:
    run(*LOADOUT_INSTALL)
    assert run("remove", loadout / "skills").code == 0
    assert (loadout / "loadout.toml").read_text() == MANIFEST
    assert run("status").out == "nothing installed\n"


def test_a_dry_run_of_a_loadout_install_writes_nothing(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    before = _files(tmp_path)
    result = run(*LOADOUT_INSTALL, "--dry-run")
    assert result.code == 0
    assert f"  write {loadout}/skills/callboard\n" in result.out
    assert result.out.endswith("dry run; nothing was changed\n")
    assert _files(tmp_path) == before
    assert not (tmp_path / "data-home").exists()


@pytest.mark.parametrize(("command", "verb"), [("update", "write"), ("remove", "remove")])
def test_a_dry_run_shows_the_change_to_an_install(
    run: Run, site: Site, skills: Path, command: str, verb: str
) -> None:
    run("install", skills)
    site.publish("2.0", CHANGED)
    result = run(command, skills, "--dry-run")
    assert result.out == f"  {verb} {skills}/callboard\ndry run; nothing was changed\n"
    assert _files(skills) == {"callboard/SKILL.md": SKILL}


def test_a_dry_run_of_a_current_install_has_nothing_to_show(run: Run, skills: Path) -> None:
    run("install", skills)
    result = run("update", skills, "--dry-run")
    assert result.out == "  no file would change\ndry run; nothing was changed\n"


def test_a_dry_run_reports_a_conflict(run: Run, skills: Path) -> None:
    (skills / "callboard").mkdir(parents=True)
    result = run("install", skills, "--dry-run")
    assert result.code == 1
    assert "callboard-skill did not install it" in result.err


@pytest.mark.usefixtures("killed_update")
def test_a_dry_run_leaves_an_interrupted_change_alone(run: Run, skills: Path) -> None:
    result = run("update", skills, "--dry-run")
    assert result.code == 1
    assert "a dry run cannot look past it" in result.err
    assert _state(run) == "interrupted; run update or remove"


@pytest.mark.parametrize(
    ("source", "harness", "message"),
    [("other", "claude", "declared: local"), ("local", "pi", "pi is absent from the active")],
    ids=["unknown source", "harness not in the profile"],
)
def test_an_unusable_loadout_choice_changes_nothing(
    run: Run, loadout: Path, source: str, harness: str, message: str
) -> None:
    before = _files(loadout)
    result = run("install", "--loadout", source, "--harness", harness)
    assert result.code == 1
    assert message in result.err
    assert _files(loadout) == before


@pytest.mark.parametrize(
    "words",
    [
        ("--loadout", "local"),
        ("somewhere", "--harness", "claude"),
        ("somewhere", "--loadout", "local", "--harness", "claude"),
        (),
    ],
    ids=["no harness", "harness without loadout", "both places", "no place"],
)
def test_an_incomplete_install_is_a_usage_error(run: Run, words: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as stopped:
        run("install", *words)
    assert stopped.value.code == 2


def test_loadout_without_a_registration_is_an_error(run: Run, tmp_path: Path) -> None:
    result = run(*LOADOUT_INSTALL)
    registry = tmp_path / "config-home" / "loadout" / "config.toml"
    assert (result.code, result.err) == (
        1,
        f"callboard-skill: no global Loadout setup; {registry} is missing\n",
    )


def test_an_unsupported_loadout_setup_is_named(run: Run, loadout: Path) -> None:
    manifest = loadout / "loadout.toml"
    manifest.write_text("[[source]]\nname = 3\n")
    result = run(*LOADOUT_INSTALL)
    assert result.code == 1
    assert str(manifest) in result.err


def test_a_garbled_loadout_record_does_not_stop_the_others(
    run: Run, skills: Path, tmp_path: Path
) -> None:
    run("install", skills)
    broken = installs.chosen(tmp_path / "data-home" / "callboard-skill", tmp_path).store
    broken.write("loadout", b'{"root": 3}', expected=None)
    result = run("status")
    assert result.code == 1
    assert result.out == f"{skills}  1.0  current\n"
    assert "cannot read the record" in result.err


def _outside_source(tmp_path: Path, loadout: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    _edit(loadout / "loadout.toml", 'path = "."', f'path = "{outside}"')
    return outside


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "no registry"])
@pytest.mark.parametrize("extra", [(), ("--dry-run",)], ids=["remove", "dry run"])
def test_removal_stops_while_the_source_was_moved(
    run: Run, loadout: Path, tmp_path: Path, extra: tuple[str, ...], registered: bool
) -> None:
    outside = _outside_source(tmp_path, loadout)
    assert run(*LOADOUT_INSTALL).code == 0
    moved = outside.rename(tmp_path / "moved")
    _edit(loadout / "loadout.toml", str(outside), str(moved))
    if not registered:
        shutil.rmtree(tmp_path / "config-home")
    before = _files(tmp_path)
    result = run("remove", outside / "skills", *extra)
    assert result.code == 1
    assert f"{moved}/skills/callboard still gets its harnesses from" in result.err
    assert f"If you moved {outside}/skills/callboard there, move it back" in result.err
    assert result.out == ""
    assert _files(tmp_path) == before


def test_removal_works_once_the_moved_source_is_back(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    outside = _outside_source(tmp_path, loadout)
    manifest = (loadout / "loadout.toml").read_text()
    run(*LOADOUT_INSTALL)
    moved = outside.rename(tmp_path / "moved")
    _edit(loadout / "loadout.toml", str(outside), str(moved))
    assert (
        "If you moved that folder, move it back first. Run remove"
        in run("update", outside / "skills").err
    )
    moved.rename(outside)
    _edit(loadout / "loadout.toml", str(moved), str(outside))
    assert run("remove", outside / "skills").code == 0
    assert (loadout / "loadout.toml").read_text() == manifest
    assert _files(outside) == {}


def test_removal_stops_while_another_source_has_the_skill(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    run(*LOADOUT_INSTALL)
    team = tmp_path / "home" / "team" / "skills" / "callboard"
    team.mkdir(parents=True)
    (team / "SKILL.md").write_bytes(b"team\n")
    _edit(loadout / "loadout.toml", "# kept", '[[source]]\nname = "team"\npath = "~/team"')
    before = _files(tmp_path)
    result = run("remove", loadout / "skills")
    assert result.code == 1
    assert f"{team} still gets its harnesses from" in result.err
    assert _files(tmp_path) == before


def test_removal_ignores_a_source_that_offers_no_skills(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    run(*LOADOUT_INSTALL)
    rules = tmp_path / "rules" / "skills" / "callboard"
    rules.mkdir(parents=True)
    (rules / "SKILL.md").write_bytes(b"unused\n")
    source = f'[[source]]\nname = "rules"\npath = "{tmp_path}/rules"\nuse = ["instructions"]'
    _edit(loadout / "loadout.toml", "# kept", source)
    assert run("remove", loadout / "skills").code == 0


@pytest.mark.parametrize("own_entry", [False, True], ids=["inherits the entry", "has its own"])
def test_removal_looks_at_profiles_that_inherit_the_entry(
    run: Run, loadout: Path, tmp_path: Path, own_entry: bool
) -> None:
    run(*LOADOUT_INSTALL)
    team = tmp_path / "team" / "skills" / "callboard"
    team.mkdir(parents=True)
    (team / "SKILL.md").write_bytes(b"team\n")
    entry = '[skills.callboard]\nharnesses = ["claude"]\n' if own_entry else ""
    (loadout / "work.toml").write_text(
        f'extends = "default"\n[[source]]\nname = "team"\npath = "{tmp_path}/team"\n{entry}'
    )
    assert run("remove", loadout / "skills").code == (0 if own_entry else 1)


def test_removal_after_the_source_was_deleted_warns_about_a_moved_copy(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    outside = _outside_source(tmp_path, loadout)
    run(*LOADOUT_INSTALL)
    shutil.rmtree(outside)
    result = run("remove", outside / "skills")
    assert result.code == 0, result.err
    assert "is not there. If you moved it, delete that copy before you sync" in result.out
    assert run("status").out == "nothing installed\n"


def _team_source(tmp_path: Path) -> str:
    team = tmp_path / "team" / "skills" / "callboard"
    team.mkdir(parents=True)
    (team / "SKILL.md").write_bytes(b"team\n")
    return f'[[source]]\nname = "team"\npath = "{tmp_path}/team"\n'


def test_removal_follows_a_default_profile_that_is_a_link(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    (loadout / "loadout.toml").rename(loadout / "base.toml")
    (loadout / "loadout.toml").symlink_to("base.toml")
    assert run(*LOADOUT_INSTALL).code == 0
    (loadout / "work.toml").write_text('extends = "default"\n' + _team_source(tmp_path))
    assert run("remove", loadout / "skills").code == 1


def test_removal_follows_another_spelling_of_a_profile(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    if not (loadout / "LOADOUT.toml").exists():
        pytest.skip("the file system tells upper from lower case")
    run(*LOADOUT_INSTALL)
    (loadout / "work.toml").write_text('extends = "LOADOUT"\n' + _team_source(tmp_path))
    assert run("remove", loadout / "skills").code == 1


@pytest.mark.parametrize("key", ["skills", "skills.callboard", "skills.callboard.harnesses"])
def test_removal_ignores_profiles_that_remove_the_entry(
    run: Run, loadout: Path, tmp_path: Path, key: str
) -> None:
    run(*LOADOUT_INSTALL)
    (loadout / "work.toml").write_text(
        f'extends = "default"\nremove = ["{key}"]\n' + _team_source(tmp_path)
    )
    (loadout / "late.toml").write_text('extends = "work"\n')
    assert run("remove", loadout / "skills").code == 0


@pytest.mark.parametrize("name", ["../outside/work", "{tmp_path}/outside/work", "linked"])
def test_removal_reads_no_profile_outside_the_root(
    run: Run, loadout: Path, tmp_path: Path, name: str
) -> None:
    run(*LOADOUT_INSTALL)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "work.toml").write_text('extends = "default"\n' + _team_source(tmp_path))
    (loadout / "linked.toml").symlink_to(outside / "work.toml")
    (loadout / "stray.toml").write_text(f'extends = "{name.format(tmp_path=tmp_path)}"\n')
    assert run("remove", loadout / "skills").code == 0


def test_removal_is_not_held_up_by_unrelated_files(run: Run, loadout: Path) -> None:
    run(*LOADOUT_INSTALL)
    os.mkfifo(loadout / "pipe.toml")
    (loadout / "deep.toml").write_text("a = " + "[" * 100_000)
    (loadout / "binary.toml").write_bytes(b"\xff\x00")
    (loadout / "circle.toml").write_text('extends = "circle"\n')
    (loadout / "number.toml").write_text("extends = 3\n")
    (loadout / "folder.toml").mkdir()
    assert run("remove", loadout / "skills").code == 0


def test_a_source_that_cannot_be_checked_is_named(run: Run, loadout: Path) -> None:
    run(*LOADOUT_INSTALL)
    (loadout / "loop").symlink_to("loop")
    (loadout / "work.toml").write_text(
        'extends = "default"\n[[source]]\nname = "team"\npath = "loop"\n'
    )
    before = (loadout / "loadout.toml").read_bytes()
    result = run("remove", loadout / "skills")
    assert result.code == 1
    assert f"cannot check the source 'loop' of {loadout}/work.toml" in result.err
    assert (loadout / "loadout.toml").read_bytes() == before


def test_a_missing_parent_profile_is_named(run: Run, loadout: Path, tmp_path: Path) -> None:
    _use_work_profile(tmp_path, loadout)
    assert run(*LOADOUT_INSTALL).code == 0
    _edit(loadout / "work.toml", '"default"', '"gone"')
    result = run("remove", loadout / "skills")
    assert result.code == 1
    assert f"cannot tell which sources {loadout}/work.toml uses" in result.err
    assert f"{loadout}/gone.toml" in result.err


def test_removal_stops_for_a_local_variant_in_the_same_source(run: Run, loadout: Path) -> None:
    run(*LOADOUT_INSTALL)
    variant = loadout / "skills" / "callboard.local"
    variant.mkdir()
    (variant / "SKILL.md").write_bytes(b"mine\n")
    result = run("remove", loadout / "skills")
    assert result.code == 1
    assert f"{variant} still gets its harnesses" in result.err


def test_removal_stops_for_a_copy_behind_a_path_with_an_accent(
    run: Run, loadout: Path, tmp_path: Path
) -> None:
    run(*LOADOUT_INSTALL)
    source = _team_source(tmp_path / "caf\u00e9")
    _edit(loadout / "loadout.toml", "# kept", source)
    assert run("remove", loadout / "skills").code == 1
