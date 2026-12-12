import ctypes
import errno
import grp
import os
import stat
import sys
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path

from callboard.errors import CallboardError

_DARWIN_ACL_TYPE_EXTENDED = 0x100
_DARWIN_ACL_FIRST_ENTRY = 0
_DARWIN_ACL_NEXT_ENTRY = -1
_DARWIN_ACL_ALLOW = 1
_DARWIN_ACL_DENY = 2
_DARWIN_ID_TYPE_UID = 0
# Read, execute, read attributes, read extattrs, read security and synchronize in sys/acl.h.
_DARWIN_ACL_READ_RIGHTS = (1 << 1) | (1 << 3) | (1 << 7) | (1 << 9) | (1 << 11) | (1 << 20)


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
def _checked_directory(
    path: Path,
    *,
    create: bool = False,
    admin_gid: int | None = None,
    executable: bool = False,
    trusted_install_uids: frozenset[int] = frozenset(),
) -> Iterator[int]:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("a canonical absolute directory is required")
    directory = _open_directory(path.anchor, None, create=False)
    try:
        for index, name in enumerate(path.parts[1:], start=1):
            child = _open_directory(name, directory, create=create)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            sticky_parent = bool(info.st_mode & stat.S_ISVTX) and (
                not executable or index < len(path.parts) - 1
            )
            if not _trusted_entry(
                info,
                directory,
                (directory, "."),
                admin_gid=admin_gid,
                trusted_install_uids=trusted_install_uids,
                sticky_parent=sticky_parent,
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


def checked_executable_directory(
    path: Path, *, trusted_install_uids: frozenset[int] = frozenset()
) -> Path:
    resolved = require_absolute(require_absolute(path).resolve(strict=True))
    with _checked_directory(
        resolved,
        admin_gid=_executable_admin_gid(),
        executable=True,
        trusted_install_uids=trusted_install_uids,
    ):
        return resolved


def checked_executable(path: Path, *, trusted_install_uids: frozenset[int] = frozenset()) -> Path:
    try:
        admin_gid = _executable_admin_gid()
        parent = require_absolute(require_absolute(path).parent.resolve(strict=True))
        with _checked_directory(
            parent, admin_gid=admin_gid, executable=True, trusted_install_uids=trusted_install_uids
        ) as directory:
            entry = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if entry.st_uid not in (0, os.geteuid()) and entry.st_uid not in trusted_install_uids:
                raise PermissionError(f"untrusted file '{path.name}'")
        resolved = require_absolute((parent / path.name).resolve(strict=True))
        with _checked_directory(
            resolved.parent,
            admin_gid=admin_gid,
            executable=True,
            trusted_install_uids=trusted_install_uids,
        ) as directory:
            fd = _open_checked_file(
                directory,
                resolved.name,
                os.O_RDONLY,
                admin_gid=admin_gid,
                trusted_install_uids=trusted_install_uids,
            )
            os.close(fd)
        if not os.access(resolved, os.X_OK):
            raise PermissionError("file is not executable")
    except (OSError, ValueError) as error:
        raise CallboardError(f"cannot use executable {path}: {error}", code="usage") from error
    return resolved
