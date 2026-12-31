import ctypes
import errno
import grp
import os
import pwd
import stat
import sys
import tomllib
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

_DARWIN_ACL_TYPE_EXTENDED = 0x100
_DARWIN_ACL_FIRST_ENTRY = 0
_DARWIN_ACL_NEXT_ENTRY = -1
_DARWIN_ACL_ALLOW = 1
_DARWIN_ACL_DENY = 2
_DARWIN_ID_TYPE_UID = 0
# Read, execute, read attributes, read extattrs, read security and synchronize in sys/acl.h.
_DARWIN_ACL_READ_RIGHTS = (1 << 1) | (1 << 3) | (1 << 7) | (1 << 9) | (1 << 11) | (1 << 20)
_MAX_SYMLINKS = 40
_MAX_CONFIG_BYTES = 256 * 1024
FEDERATION_PATH = "CALLBOARD_FEDERATION_PATH"


class UnlinkedFileError(PermissionError):
    pass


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


def _open_search_directory(name: str, parent: int | None) -> int:
    search = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
    return os.open(name, search | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)


def _untrusted_writes(info: os.stat_result, admin_gid: int | None) -> bool:
    return bool(
        info.st_mode & stat.S_IWOTH or (info.st_mode & stat.S_IWGRP and info.st_gid != admin_gid)
    )


def _darwin_acl_owner_grant(library: ctypes.CDLL, entry: ctypes.c_void_p, owner: int) -> bool:
    qualifier = ctypes.c_void_p(library.acl_get_qualifier(entry))
    if not qualifier:
        return False
    try:
        account_id = ctypes.c_uint32()
        account_type = ctypes.c_int()
        return (
            library.mbr_uuid_to_id(qualifier, ctypes.byref(account_id), ctypes.byref(account_type))
            == 0
            and account_type.value == _DARWIN_ID_TYPE_UID
            and account_id.value in (0, owner)
        )
    finally:
        library.acl_free(qualifier)


def _darwin_acl_is_trusted(fd: int, owner: int) -> bool:
    library = ctypes.CDLL(None, use_errno=True)
    library.acl_get_fd_np.restype = ctypes.c_void_p
    library.acl_get_qualifier.restype = ctypes.c_void_p
    acl = ctypes.c_void_p(library.acl_get_fd_np(fd, _DARWIN_ACL_TYPE_EXTENDED))
    if not acl:
        return ctypes.get_errno() == errno.ENOENT
    try:
        if library.acl_valid(acl) != 0:
            return False
        entry = ctypes.c_void_p()
        tag = ctypes.c_int()
        rights = ctypes.c_uint64()
        entry_id = _DARWIN_ACL_FIRST_ENTRY
        while library.acl_get_entry(acl, entry_id, ctypes.byref(entry)) == 0:
            entry_id = _DARWIN_ACL_NEXT_ENTRY
            if library.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                return False
            if tag.value == _DARWIN_ACL_DENY:
                continue
            if (
                tag.value != _DARWIN_ACL_ALLOW
                or library.acl_get_permset_mask_np(entry, ctypes.byref(rights)) != 0
                or (
                    rights.value & ~_DARWIN_ACL_READ_RIGHTS
                    and not _darwin_acl_owner_grant(library, entry, owner)
                )
            ):
                return False
        return ctypes.get_errno() == errno.EINVAL
    finally:
        library.acl_free(acl)


def _trusted_entry(
    info: os.stat_result,
    fd: int,
    location: tuple[int, str],
    *,
    admin_gid: int | None,
    trusted_install_uids: frozenset[int],
    sticky_parent: bool = False,
) -> bool:
    default_owner = info.st_uid in (0, os.geteuid())
    if _untrusted_writes(info, admin_gid):
        return default_owner and sticky_parent
    directory, name = location
    return default_owner or (
        info.st_uid in trusted_install_uids
        and not (info.st_mode & stat.S_IWGRP and info.st_gid in (os.getegid(), *os.getgroups()))
        and not os.access(name, os.W_OK, dir_fd=directory, effective_ids=True)
        and (sys.platform != "darwin" or _darwin_acl_is_trusted(fd, info.st_uid))
    )


@contextmanager
def checked_directory(path: Path, *, create: bool = False) -> Iterator[int]:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("a canonical absolute directory is required")
    directory = _open_directory(path.anchor, None, create=False)
    try:
        for name in path.parts[1:]:
            child = _open_directory(name, directory, create=create)
            # Hand over before closing; a signal handler can raise as os.close returns.
            closing, directory = directory, child
            os.close(closing)
            info = os.fstat(directory)
            sticky_parent = bool(info.st_mode & stat.S_ISVTX)
            if not _trusted_entry(
                info,
                directory,
                (directory, "."),
                admin_gid=None,
                trusted_install_uids=frozenset(),
                sticky_parent=sticky_parent,
            ):
                raise PermissionError(f"untrusted directory component '{name}'")
        yield directory
    finally:
        os.close(directory)


def _open_checked_file(
    directory: int,
    name: str,
    flags: int,
    *,
    private: bool = False,
    admin_gid: int | None = None,
    trusted_install_uids: frozenset[int] = frozenset(),
) -> int:
    fd = os.open(
        name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600, dir_fd=directory
    )
    try:
        info = os.fstat(fd)
        trusted = (
            info.st_uid == os.geteuid() and not info.st_mode & 0o077
            if private
            else _trusted_entry(
                info,
                fd,
                (directory, name),
                admin_gid=admin_gid,
                trusted_install_uids=trusted_install_uids,
            )
        )
        if stat.S_ISREG(info.st_mode) and trusted:
            if info.st_nlink == 1:
                return fd
            if info.st_nlink == 0:
                raise UnlinkedFileError(f"untrusted file '{name}'")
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


def _check_exec_directory(
    fd: int,
    path: Path,
    admin_gid: int | None,
    installers: frozenset[int],
    *,
    ancestor: bool = False,
) -> None:
    info = os.fstat(fd)
    if not _trusted_entry(
        info,
        fd,
        (fd, "."),
        admin_gid=admin_gid,
        trusted_install_uids=installers,
        sticky_parent=ancestor and bool(info.st_mode & stat.S_ISVTX),
    ):
        raise PermissionError(f"untrusted directory component '{path.name}'")


def _open_executable(
    directory: int, name: str, admin_gid: int | None, installers: frozenset[int]
) -> None:
    fd = _open_checked_file(
        directory, name, os.O_RDONLY, admin_gid=admin_gid, trusted_install_uids=installers
    )
    try:
        if not os.access(name, os.X_OK, dir_fd=directory, effective_ids=True):
            raise PermissionError("file is not executable")
    finally:
        os.close(fd)


def _walk_executable_path(path: Path, installers: frozenset[int], *, directory_only: bool) -> Path:
    remaining = deque(require_absolute(path).parts[1:])
    parent = Path(path.anchor)
    fd = _open_search_directory(parent.anchor, None)
    try:
        admin_gid = _executable_admin_gid()
        owners = {0, os.geteuid(), *installers}
        links = 0
        while remaining:
            name = remaining.popleft()
            if name == ".":
                continue
            if name == "..":
                previous = _open_search_directory("..", fd)
                closing, fd = fd, previous
                os.close(closing)
                parent = parent.parent
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                if info.st_uid not in owners:
                    raise PermissionError(f"untrusted symlink '{name}'")
                if not remaining and not directory_only:
                    _check_exec_directory(fd, parent, admin_gid, installers)
                links += 1
                if links > _MAX_SYMLINKS:
                    raise OSError(errno.ELOOP, "too many symbolic links", str(path))
                target = os.readlink(name, dir_fd=fd)
                if not target.isprintable():
                    raise ValueError("symbolic link target contains control characters")
                if target.startswith("/"):
                    root = _open_search_directory(Path(target).anchor, None)
                    closing, fd = fd, root
                    os.close(closing)
                    parent = Path(Path(target).anchor)
                if target.endswith("/"):
                    remaining.appendleft(".")
                remaining.extendleft(reversed([part for part in target.split("/") if part]))
            elif remaining or directory_only:
                child = _open_search_directory(name, fd)
                closing, fd = fd, child
                os.close(closing)
                parent /= name
                _check_exec_directory(fd, parent, admin_gid, installers, ancestor=bool(remaining))
            else:
                _check_exec_directory(fd, parent, admin_gid, installers)
                _open_executable(fd, name, admin_gid, installers)
                return parent / name
        if not directory_only:
            raise PermissionError("expected an executable file")
        _check_exec_directory(fd, parent, admin_gid, installers)
        return parent
    finally:
        os.close(fd)


def checked_executable_directory(
    path: Path, *, trusted_install_uids: frozenset[int] = frozenset()
) -> Path:
    return _walk_executable_path(path, trusted_install_uids, directory_only=True)


def resolve_executable(path: Path, *, trusted_install_uids: frozenset[int] = frozenset()) -> Path:
    return _walk_executable_path(path, trusted_install_uids, directory_only=False)


def resolved_search_path(raw: str, installers: frozenset[int]) -> str:
    directories = [
        str(checked_executable_directory(Path(part), trusted_install_uids=installers))
        for part in raw.split(os.pathsep)
    ]
    if any(os.pathsep in directory for directory in directories):
        raise ValueError("an executable directory contains the PATH separator")
    return os.pathsep.join(dict.fromkeys(directories))


def trusted_installer_uids(value: object) -> frozenset[int]:
    if not isinstance(value, list) or not all(
        isinstance(name, str) and name and name.isprintable() for name in value
    ):
        raise ValueError("expected a list of local account names")
    uids = set()
    for name in value:
        try:
            uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError as error:
            raise ValueError(f"unknown local account {name!r}") from error
    return frozenset(uids)


def read_protected_config(path: Path) -> str:
    with (
        checked_directory(path.parent) as directory,
        os.fdopen(open_checked_file(directory, path.name, os.O_RDONLY), "rb") as source,
    ):
        data = source.read(_MAX_CONFIG_BYTES + 1)
    if len(data) > _MAX_CONFIG_BYTES:
        raise ValueError("config exceeds the maximum size")
    return data.decode("utf-8")


def _launch(arguments: Sequence[str]) -> None:
    config, executable, *argv = arguments
    federation = tomllib.loads(read_protected_config(Path(config))).get("federation")
    if not isinstance(federation, dict):
        raise TypeError("federation configuration is required")
    installers = trusted_installer_uids(federation.get("trusted_install_users", []))
    program = resolve_executable(Path(executable), trusted_install_uids=installers)
    env = dict(os.environ)
    if argv[:2] == ["federation", "worker"]:
        search_path = env["PATH"]
        env[FEDERATION_PATH] = search_path
        env["PATH"] = resolved_search_path(search_path, installers)
    os.execve(program, [str(program), *argv], env)  # noqa: S606


if __name__ == "__main__":
    try:
        _launch(sys.argv[1:])
    except (OSError, TypeError, ValueError) as error:
        print(f"callboard: cannot start federation: {error}", file=sys.stderr)
        raise SystemExit(1) from error
