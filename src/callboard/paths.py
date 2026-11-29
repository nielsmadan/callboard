import grp
import os
import stat
import sys
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path

from callboard.errors import CallboardError


def _xdg(env: Mapping[str, str], name: str, fallback: tuple[str, ...]) -> Path:
    raw = env.get(name, "")
    if not raw:
        home = env.get("HOME", "")
        return (Path(home) if home else Path.home()).joinpath(*fallback)
    base = Path(raw)
    if not base.is_absolute():
        raise CallboardError(
            f"{name} must be an absolute path; got '{raw}'", code="invalid_environment"
        )
    return base


def data_dir(env: Mapping[str, str]) -> Path:
    return _xdg(env, "XDG_DATA_HOME", (".local", "share")) / "callboard"


def store_path(env: Mapping[str, str]) -> Path:
    return data_dir(env) / "callboard.sqlite"


def attachments_dir(env: Mapping[str, str]) -> Path:
    return data_dir(env) / "attachments"


def config_path(env: Mapping[str, str]) -> Path:
    return _xdg(env, "XDG_CONFIG_HOME", (".config",)) / "callboard" / "config.toml"


def _open_directory(name: str, parent: int | None, *, create: bool) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        return os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
    with suppress(FileExistsError):
        os.mkdir(name, mode=0o700, dir_fd=parent)
    return os.open(name, flags, dir_fd=parent)


def _untrusted_writes(info: os.stat_result, admin_gid: int | None) -> bool:
    return bool(
        info.st_mode & stat.S_IWOTH or (info.st_mode & stat.S_IWGRP and info.st_gid != admin_gid)
    )


@contextmanager
def _checked_directory(
    path: Path, *, create: bool = False, admin_gid: int | None = None, executable: bool = False
) -> Iterator[int]:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("a canonical absolute directory is required")
    directory = _open_directory(path.anchor, None, create=False)
    try:
        uid = os.geteuid()
        for index, name in enumerate(path.parts[1:], start=1):
            child = _open_directory(name, directory, create=create)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            sticky_parent = info.st_mode & stat.S_ISVTX and (
                not executable or index < len(path.parts) - 1
            )
            if info.st_uid not in (0, uid) or (
                _untrusted_writes(info, admin_gid) and not sticky_parent
            ):
                raise PermissionError(f"untrusted directory component '{name}'")
        yield directory
    finally:
        os.close(directory)


def checked_directory(path: Path, *, create: bool = False) -> AbstractContextManager[int]:
    return _checked_directory(path, create=create)


def _open_checked_file(
    directory: int,
    name: str,
    flags: int,
    *,
    private: bool = False,
    admin_gid: int | None = None,
) -> int:
    fd = os.open(
        name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600, dir_fd=directory
    )
    try:
        info = os.fstat(fd)
        uid = os.geteuid()
        trusted = (
            info.st_uid == uid and not info.st_mode & 0o077
            if private
            else info.st_uid in (0, uid) and not _untrusted_writes(info, admin_gid)
        )
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and trusted:
            return fd
        raise PermissionError(f"untrusted file '{name}'")
    except BaseException:
        os.close(fd)
        raise


def open_checked_file(directory: int, name: str, flags: int, *, private: bool = False) -> int:
    return _open_checked_file(directory, name, flags, private=private)


def require_absolute(path: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts or not str(path).isprintable():
        raise ValueError("a canonical absolute path without control characters is required")
    return path


def _executable_admin_gid() -> int | None:
    if sys.platform == "darwin":
        with suppress(KeyError):
            return grp.getgrnam("admin").gr_gid
    return None


def checked_executable_directory(path: Path) -> Path:
    resolved = require_absolute(require_absolute(path).resolve(strict=True))
    with _checked_directory(resolved, admin_gid=_executable_admin_gid(), executable=True):
        return resolved


def checked_executable(path: Path) -> Path:
    try:
        admin_gid = _executable_admin_gid()
        parent = require_absolute(require_absolute(path).parent.resolve(strict=True))
        with _checked_directory(parent, admin_gid=admin_gid, executable=True) as directory:
            entry = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if entry.st_uid not in (0, os.geteuid()):
                raise PermissionError(f"untrusted file '{path.name}'")
        resolved = require_absolute((parent / path.name).resolve(strict=True))
        with _checked_directory(resolved.parent, admin_gid=admin_gid, executable=True) as directory:
            fd = _open_checked_file(directory, resolved.name, os.O_RDONLY, admin_gid=admin_gid)
            os.close(fd)
        if not os.access(resolved, os.X_OK):
            raise PermissionError("file is not executable")
    except (OSError, ValueError) as error:
        raise CallboardError(f"cannot use executable {path}: {error}", code="usage") from error
    return resolved
