from collections.abc import Mapping
from pathlib import Path

from callboard.errors import CallboardError
from callboard.trusted_paths import (
    UnlinkedFileError,
    checked_directory,
    checked_executable_directory,
    open_checked_file,
    require_absolute,
    resolve_executable,
)

__all__ = [
    "UnlinkedFileError",
    "attachments_dir",
    "checked_directory",
    "checked_executable",
    "checked_executable_directory",
    "config_path",
    "data_dir",
    "open_checked_file",
    "require_absolute",
    "store_path",
]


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


def checked_executable(path: Path, *, trusted_install_uids: frozenset[int] = frozenset()) -> Path:
    try:
        return resolve_executable(path, trusted_install_uids=trusted_install_uids)
    except (OSError, ValueError) as error:
        raise CallboardError(f"cannot use executable {path}: {error}", code="usage") from error
