import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from callboard.errors import CallboardError
from callboard.paths import (
    checked_directory,
    checked_executable,
    checked_executable_directory,
    data_dir,
    store_path,
)
from helpers import fake_path_owner


def test_data_dir_is_under_xdg_data_home() -> None:
    assert data_dir({"XDG_DATA_HOME": "/x/data"}) == Path("/x/data/callboard")


def test_data_dir_defaults_under_home_when_xdg_is_unset_or_empty() -> None:
    expected = Path("/h/.local/share/callboard")
    assert data_dir({"HOME": "/h"}) == expected
    assert data_dir({"HOME": "/h", "XDG_DATA_HOME": ""}) == expected


def test_relative_xdg_data_home_is_refused() -> None:
    with pytest.raises(CallboardError) as caught:
        data_dir({"XDG_DATA_HOME": "rel/data"})
    assert (caught.value.code, caught.value.exit_code, str(caught.value)) == (
        "invalid_environment",
        1,
        "XDG_DATA_HOME must be an absolute path; got 'rel/data'",
    )


def test_store_lives_in_the_data_dir() -> None:
    assert store_path({"XDG_DATA_HOME": "/x"}) == Path("/x/callboard/callboard.sqlite")


@pytest.mark.parametrize("untrusted", ["prefix", "current"])
def test_executable_checks_directories_and_symlinks_before_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, untrusted: str
) -> None:
    root = tmp_path.resolve()
    prefix, release = root / "prefix", root / "release"
    prefix.mkdir()
    release.mkdir()
    current = prefix / "current"
    current.symlink_to(release)
    program = release / "callboard"
    program.touch(mode=0o755)
    fake_path_owner(monkeypatch, os.geteuid() + 1, prefix if untrusted == "prefix" else current)

    with pytest.raises(CallboardError, match=rf"untrusted .* '{untrusted}'"):
        checked_executable(current / "callboard")


@pytest.mark.parametrize(
    ("mode", "admin_group", "caller_can_write", "accepted"),
    [
        (0o755, False, False, True),
        (0o775, False, False, False),
        (0o1777, True, False, False),
        (0o775, True, False, True),
        (0o775, True, True, False),
    ],
)
def test_executable_directory_checks_installer_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: int,
    admin_group: bool,
    caller_can_write: bool,
    accepted: bool,
) -> None:
    installer = tmp_path.resolve() / "installed"
    bins = installer / "bin"
    bins.mkdir(parents=True)
    installer.chmod(mode)
    owner = os.geteuid() + 1
    group = installer.stat().st_gid
    admin_gid = group if admin_group else None
    monkeypatch.setattr("callboard.trusted_paths._executable_admin_gid", lambda: admin_gid)
    monkeypatch.setattr(os, "getegid", lambda: group + 1)
    monkeypatch.setattr(os, "getgroups", list)
    fake_path_owner(monkeypatch, owner, installer, caller_can_write=caller_can_write)
    uids = frozenset({owner})

    if accepted:
        assert checked_executable_directory(bins, trusted_install_uids=uids) == bins
        with pytest.raises(PermissionError, match="untrusted directory component 'installed'"):
            checked_executable_directory(bins, trusted_install_uids=frozenset({owner + 1}))
        with (
            pytest.raises(PermissionError, match="untrusted directory component 'installed'"),
            checked_directory(bins),
        ):
            pytest.fail("installer ownership was accepted for a data directory")
    else:
        with pytest.raises(PermissionError, match="untrusted directory component 'installed'"):
            checked_executable_directory(bins, trusted_install_uids=uids)


def test_installer_directory_refuses_write_mode_for_callers_admin_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path.resolve() / "installed"
    directory.mkdir()
    directory.chmod(0o775)
    owner = os.geteuid() + 1
    group = directory.stat().st_gid
    monkeypatch.setattr("callboard.trusted_paths._executable_admin_gid", lambda: group)
    monkeypatch.setattr(os, "getgroups", lambda: [group])
    fake_path_owner(monkeypatch, owner, directory)

    with pytest.raises(PermissionError, match="untrusted directory component 'installed'"):
        checked_executable_directory(directory, trusted_install_uids=frozenset({owner}))


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS ACLs")
@pytest.mark.parametrize(
    ("is_directory", "acl_entry", "accepted"),
    [
        (True, "everyone allow list", True),
        (True, "everyone deny delete", True),
        (True, "everyone allow add_file", False),
        (False, "everyone allow write", False),
        (False, "user:root allow write", True),
    ],
)
def test_installer_path_checks_macos_acl_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_directory: bool,
    acl_entry: str,
    accepted: bool,
) -> None:
    path = tmp_path.resolve() / "installed"
    if is_directory:
        path.mkdir(mode=0o755)
    else:
        path.touch()
        path.chmod(0o755)
    subprocess.run(
        ["/bin/chmod", "+a", acl_entry, str(path)], capture_output=True, check=True, timeout=5
    )
    owner = os.geteuid() + 1
    fake_path_owner(monkeypatch, owner, path)
    trusted_uids = frozenset({owner})
    check_path = checked_executable_directory if is_directory else checked_executable

    if accepted:
        assert check_path(path, trusted_install_uids=trusted_uids) == path
    else:
        error = PermissionError if is_directory else CallboardError
        with pytest.raises(error, match=r"untrusted .* 'installed'"):
            check_path(path, trusted_install_uids=trusted_uids)


def _track_descriptors(
    monkeypatch: pytest.MonkeyPatch, on_close: Callable[[os.stat_result], None] = lambda _info: None
) -> list[int]:
    live: list[int] = []
    real_open, real_close = os.open, os.close

    def tracked_open(
        path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        live.append(fd)
        return fd

    def tracked_close(fd: int) -> None:
        info = os.fstat(fd)
        real_close(fd)
        live.remove(fd)
        on_close(info)

    monkeypatch.setattr(os, "open", tracked_open)
    monkeypatch.setattr(os, "close", tracked_close)
    return live


def _stop_after_closing(directory: Path) -> Callable[[os.stat_result], None]:
    target = directory.stat()

    def stop(info: os.stat_result) -> None:
        if os.path.samestat(info, target):
            raise SystemExit(0)

    return stop


def test_directory_walk_keeps_a_stop_raised_after_closing_a_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path.resolve() / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    live = _track_descriptors(monkeypatch, _stop_after_closing(parent))

    with pytest.raises(SystemExit) as stopped, checked_directory(child):
        pytest.fail("the walk continued after the stop")

    assert stopped.value.code == 0
    assert live == []


@pytest.mark.parametrize("step", ["child", "parent-link", "absolute-link"])
def test_executable_walk_keeps_a_stop_raised_after_closing_a_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    root = tmp_path.resolve()
    parent, release = root / "parent", root / "release"
    (parent / "child").mkdir(parents=True)
    release.mkdir()
    (parent / "parent-link").symlink_to("../release")
    (parent / "absolute-link").symlink_to(release)
    live = _track_descriptors(monkeypatch, _stop_after_closing(parent))

    with pytest.raises(SystemExit) as stopped:
        checked_executable_directory(parent / step)

    assert stopped.value.code == 0
    assert live == []


def test_directory_walk_closes_its_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path.resolve()
    live = _track_descriptors(monkeypatch)

    with checked_directory(directory) as fd:
        assert live == [fd]
        assert os.path.samestat(os.fstat(fd), directory.stat())

    assert live == []


def test_refused_directory_walk_closes_its_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = tmp_path.resolve() / "refused"
    refused.mkdir()
    refused.chmod(0o777)
    live = _track_descriptors(monkeypatch)

    with (
        pytest.raises(PermissionError, match="untrusted directory component 'refused'"),
        checked_directory(refused),
    ):
        pytest.fail("a writable directory was accepted")

    assert live == []
