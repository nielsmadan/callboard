import fcntl
import json
import os
import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, cast

from callboard.errors import CallboardError

DEFAULT_MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
DEFAULT_PING_COMMAND = ("bellhop",)
DEFAULT_HELPER = "callboard-camlock"
MIN_SCREENING_TIMEOUT = 0.05
MAX_SCREENING_TIMEOUT = 30.0
DEFAULT_SCREENING_TIMEOUT = 2.0
DEFAULT_FLAG_THRESHOLD = 0.5
DEFAULT_REJECT_THRESHOLD = 0.9
MAX_MODEL_LENGTH = 256
MAX_HELPER_LENGTH = 1024
KEYS = frozenset({"max_attachment_bytes", "ping_command", "security"})
SECURITY_KEYS = frozenset(
    {
        "enabled",
        "mode",
        "model",
        "provider",
        "credential_source",
        "credential_ref",
        "helper",
        "timeout",
        "flag_threshold",
        "reject_threshold",
    }
)
_MODEL_ID = re.compile(r"[a-zA-Z0-9][\w.-]*/[a-zA-Z0-9][\w./:@+-]*", re.ASCII)
_ROUTER_MODELS = frozenset(
    {
        "nvidia/switchyard",
        "openrouter/auto-beta",
        "openrouter/auto-code",
        "openrouter/bodybuilder",
        "openrouter/free",
        "openrouter/fusion",
        "openrouter/fusion-flash",
        "openrouter/pareto-code",
        "typesafe/jev-router",
    }
)
_CREDENTIAL_REF = re.compile(r"[0-9a-f]{32}")

type ScreeningMode = Literal["llm", "decisions"]
type CredentialSource = Literal["environment", "app_key"]


@dataclass(frozen=True)
class SecurityConfig:
    enabled: bool = False
    mode: ScreeningMode | None = None
    model: str | None = None
    provider: Literal["openrouter"] = "openrouter"
    credential_source: CredentialSource = "environment"
    credential_ref: str | None = None
    helper: str = DEFAULT_HELPER
    timeout: float = DEFAULT_SCREENING_TIMEOUT
    flag_threshold: float = DEFAULT_FLAG_THRESHOLD
    reject_threshold: float = DEFAULT_REJECT_THRESHOLD


@dataclass(frozen=True)
class Config:
    max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES
    ping_command: tuple[str, ...] = DEFAULT_PING_COMMAND
    security: SecurityConfig = SecurityConfig()


@dataclass(frozen=True)
class ConfigDocument:
    text: str | None
    has_security: bool
    config: Config


def valid_model_id(value: object) -> bool:
    if (
        not isinstance(value, str)
        or len(value) > MAX_MODEL_LENGTH
        or _MODEL_ID.fullmatch(value) is None
    ):
        return False
    normalized = value.lower()
    base, *variants = normalized.split(":")
    return (
        base not in _ROUTER_MODELS
        and base.partition("/")[2] != "auto"
        and "online" not in variants
        and "@preset/" not in normalized
    )


def valid_credential_ref(value: object) -> bool:
    return isinstance(value, str) and _CREDENTIAL_REF.fullmatch(value) is not None


def _table_error(path: Path, detail: str) -> CallboardError:
    return CallboardError(f"{path}: security {detail}", code="invalid_config")


def _unknown_keys(path: Path, raw: Mapping[str, object], keys: frozenset[str], prefix: str) -> None:
    unknown = sorted(set(raw) - keys)
    if unknown:
        raise CallboardError(
            f"{path}: unknown {prefix}key{'s' if len(unknown) > 1 else ''}"
            f" {', '.join(repr(key) for key in unknown)}",
            code="invalid_config",
        )


def _number(
    raw: Mapping[str, object], name: str, default: float, low: float, high: float, path: Path
) -> float:
    value = raw.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise _table_error(path, f"{name} must be a number from {low:g} to {high:g}")
    return float(value)


def parse_security(raw: Mapping[str, object], path: Path) -> SecurityConfig:
    _unknown_keys(path, raw, SECURITY_KEYS, "security ")
    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise _table_error(path, "enabled must be true or false")
    mode = raw.get("mode")
    if (enabled or "mode" in raw) and mode not in ("llm", "decisions"):
        raise _table_error(path, "mode must be llm or decisions")
    model = raw.get("model")
    if (enabled or "model" in raw) and not valid_model_id(model):
        raise _table_error(path, "model must be a specific model ID in owner/model form")
    provider = raw.get("provider", "openrouter")
    if provider != "openrouter":
        raise _table_error(path, "provider must be openrouter")
    source = raw.get("credential_source", "environment")
    if source not in ("environment", "app_key"):
        raise _table_error(path, "credential_source must be environment or app_key")
    reference = raw.get("credential_ref")
    if source == "app_key" and not valid_credential_ref(reference):
        raise _table_error(path, "credential_ref must be set by security setup for an app key")
    if source == "environment" and "credential_ref" in raw:
        raise _table_error(path, "credential_ref requires an app key")
    helper = raw.get("helper", DEFAULT_HELPER)
    if (
        not isinstance(helper, str)
        or not helper
        or len(helper) > MAX_HELPER_LENGTH
        or not helper.isprintable()
        or helper != helper.strip()
        or ("/" in helper and not Path(helper).is_absolute())
    ):
        raise _table_error(path, "helper must name one executable or give its absolute path")
    timeout = _number(
        raw,
        "timeout",
        DEFAULT_SCREENING_TIMEOUT,
        MIN_SCREENING_TIMEOUT,
        MAX_SCREENING_TIMEOUT,
        path,
    )
    flag = _number(raw, "flag_threshold", DEFAULT_FLAG_THRESHOLD, 0.0, 1.0, path)
    reject = _number(raw, "reject_threshold", DEFAULT_REJECT_THRESHOLD, 0.0, 1.0, path)
    if not 0 < flag < reject < 1:
        raise _table_error(
            path, "thresholds must satisfy 0 < flag_threshold < reject_threshold < 1"
        )
    return SecurityConfig(
        enabled=enabled,
        mode=cast("ScreeningMode | None", mode),
        model=model if isinstance(model, str) else None,
        credential_source="app_key" if source == "app_key" else "environment",
        credential_ref=reference if isinstance(reference, str) else None,
        helper=helper,
        timeout=timeout,
        flag_threshold=flag,
        reject_threshold=reject,
    )


def _read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise CallboardError(f"cannot read {path}: {error}", code="invalid_config") from error


def read_config(path: Path) -> ConfigDocument:
    text = _read_text(path)
    try:
        raw = tomllib.loads(text or "")
    except tomllib.TOMLDecodeError as error:
        raise CallboardError(f"cannot read {path}: {error}", code="invalid_config") from error
    _unknown_keys(path, raw, KEYS, "")
    limit = raw.get("max_attachment_bytes", DEFAULT_MAX_ATTACHMENT_BYTES)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise CallboardError(
            f"{path}: max_attachment_bytes must be a positive integer; got {limit!r}",
            code="invalid_config",
        )
    command = raw.get("ping_command", list(DEFAULT_PING_COMMAND))
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        raise CallboardError(
            f"{path}: ping_command must be a non-empty list of strings; got {command!r}",
            code="invalid_config",
        )
    security = raw.get("security", {"enabled": False})
    if not isinstance(security, dict):
        raise _table_error(path, "must be a table")
    config = Config(limit, tuple(command), parse_security(security, path))
    return ConfigDocument(text, "security" in raw, config)


def load_config(path: Path) -> Config:
    return read_config(path).config


def _statements(text: str) -> Iterator[tuple[str, dict[str, object]]]:
    pending = ""
    for line in StringIO(text):
        pending += line
        try:
            parsed = tomllib.loads(pending)
        except tomllib.TOMLDecodeError:
            continue
        yield pending, parsed
        pending = ""
    if pending:
        yield pending, tomllib.loads(pending)


def _inline_comment(statement: str) -> str:
    for marker in re.finditer("#", statement):
        try:
            tomllib.loads(statement[: marker.start()])
        except tomllib.TOMLDecodeError:
            continue
        indent = statement[: len(statement) - len(statement.lstrip(" \t"))]
        return indent + statement[marker.start() :]
    return ""


def _base_text(document: ConfigDocument) -> tuple[str, bool]:
    text = document.text or ""
    if not document.has_security:
        return text, False
    retained: list[str] = []
    in_security = False
    for statement, parsed in _statements(text):
        if "security" in parsed and statement.lstrip().startswith("["):
            in_security = True
            retained.append(statement)
        elif "security" in parsed or (in_security and parsed):
            retained.append(_inline_comment(statement))
        else:
            retained.append(statement)
    return "".join(retained), in_security


def _toml_values(fields: Mapping[str, object]) -> str:
    encoded = ((key, json.dumps(value, ensure_ascii=False)) for key, value in fields.items())
    return "".join(f"{key} = {value}\n" for key, value in encoded).replace("\x7f", r"\u007f")


def write_security(path: Path, previous: ConfigDocument, fields: Mapping[str, object]) -> None:
    parse_security(fields, path)
    base, has_header = _base_text(previous)
    if base and not base.endswith("\n"):
        base += "\n"
    if not has_header:
        separator = "\n" if base and not base.endswith(("\n\n", "\r\n\r\n")) else ""
        base += f"{separator}[security]\n"
    text = base + _toml_values(fields)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            if _read_text(path) != previous.text:
                raise _table_error(path, "setup found concurrent config changes; retry setup")
            with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
                staging = Path(temporary.name)
                try:
                    temporary.write(text.encode("utf-8"))
                    temporary.close()
                    staging.replace(path)
                finally:
                    staging.unlink(missing_ok=True)
        finally:
            os.close(directory)
    except OSError as error:
        raise CallboardError(f"cannot write {path}: {error}", code="invalid_config") from error
