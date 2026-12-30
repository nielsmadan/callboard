import fcntl
import ipaddress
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
from callboard.mentions import BROADCASTS
from callboard.refs import NAME
from callboard.trusted_paths import read_protected_config, trusted_installer_uids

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
DEFAULT_AUTOJOIN_TIMEOUT = 18.0
MIN_AUTOJOIN_TIMEOUT = 0.5
MAX_AUTOJOIN_TIMEOUT = 30.0
DEFAULT_AUTOJOIN_WAIT = 6.0
MAX_AUTOJOIN_WAIT = 30.0
MIN_AUTOJOIN_POLL = 0.05
MAX_AUTOJOIN_POLL = 5.0
DEFAULT_AUTOJOIN_POLL = 0.5
MAX_SKIP_NOTE_LENGTH = 2000
MAX_SKIP_REGEX_LENGTH = 256
AUTOJOIN_HARNESSES = frozenset({"plain", "claude", "codex", "cursor", "antigravity"})
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}", re.ASCII)
KEYS = frozenset(
    {
        "max_attachment_bytes",
        "ping_command",
        "security",
        "federation",
        "auto_reclaim_handles",
        "autojoin",
        "away",
    }
)
AUTOJOIN_KEYS = frozenset(
    {
        "enabled",
        "timeout",
        "wait_seconds",
        "poll_interval",
        "project_group",
        "exclude_group_paths",
        "end_away",
        "skip",
    }
)
AWAY_KEYS = frozenset({"allow_group_rings"})
AWAY_GROUP_RING_KEYS = frozenset({"sender", "group", "recipient"})
AUTOJOIN_SKIP_KEYS = frozenset(
    {"harnesses", "env", "env_value", "cwd_name_regex", "cwd_paths", "note"}
)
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
FEDERATION_KEYS = frozenset({"machine", "peers", "trusted_install_users"})
PEER_KEYS = frozenset(
    {
        "user",
        "addresses",
        "port",
        "identity_file",
        "known_hosts_file",
        "allow_wake",
        "allow_interrupt",
    }
)
SSH_USER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}")
DNS_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
DNS_NAME = re.compile(rf"{DNS_LABEL}(?:\.{DNS_LABEL})*\.?")
DNS_NAME_LIMIT = 253
PORT_LIMIT = 65_535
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
type AutojoinHarness = Literal["plain", "claude", "codex", "cursor", "antigravity"]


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
class Peer:
    name: str
    user: str
    addresses: tuple[str, ...]
    port: int
    identity_file: Path
    known_hosts_file: Path
    allow_wake: bool = False
    allow_interrupt: bool = False


@dataclass(frozen=True)
class Federation:
    machine: str
    peers: tuple[Peer, ...]
    trusted_install_uids: frozenset[int] = frozenset()


@dataclass(frozen=True)
class AutojoinSkipRule:
    harnesses: tuple[AutojoinHarness, ...] = ()
    env: str | None = None
    env_value: str | None = None
    cwd_name_regex: str | None = None
    cwd_paths: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True)
class AutojoinConfig:
    enabled: bool = True
    timeout: float = DEFAULT_AUTOJOIN_TIMEOUT
    wait_seconds: float = DEFAULT_AUTOJOIN_WAIT
    poll_interval: float = DEFAULT_AUTOJOIN_POLL
    project_group: bool = True
    exclude_group_paths: tuple[str, ...] = ()
    end_away: bool = True
    skip: tuple[AutojoinSkipRule, ...] = ()


@dataclass(frozen=True)
class AwayGroupRingRule:
    sender: str
    group: str
    recipient: str


@dataclass(frozen=True)
class AwayConfig:
    allow_group_rings: tuple[AwayGroupRingRule, ...] = ()


@dataclass(frozen=True)
class Config:
    max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES
    ping_command: tuple[str, ...] = DEFAULT_PING_COMMAND
    security: SecurityConfig = SecurityConfig()
    federation: Federation | None = None
    auto_reclaim_handles: tuple[str, ...] = ()
    autojoin: AutojoinConfig = AutojoinConfig()
    away: AwayConfig = AwayConfig()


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


def _unknown_keys(
    raw: Mapping[str, object], keys: frozenset[str], context: str, prefix: str = ""
) -> None:
    unknown = sorted(set(raw) - keys)
    if unknown:
        raise CallboardError(
            f"{context}: unknown {prefix}key{'s' if len(unknown) > 1 else ''}"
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
    _unknown_keys(raw, SECURITY_KEYS, str(path), "security ")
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


def _invalid(field: str, expected: str) -> CallboardError:
    return CallboardError(f"{field} must be {expected}", code="invalid_config")


def _table(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _invalid(field, "a table")
    return value


def _is_address(value: object) -> bool:
    if not isinstance(value, str) or "%" in value:
        return False
    if len(value.rstrip(".")) <= DNS_NAME_LIMIT and DNS_NAME.fullmatch(value):
        return True
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _addresses(value: object, field: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or not all(_is_address(address) for address in value)
        or len(set(value)) != len(value)
    ):
        raise _invalid(field, "a non-empty list of distinct hostnames or IP addresses")
    return tuple(value)


def _ssh_file(value: object, field: str) -> Path:
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or "%" in value
        or "${" in value
        or not Path(value).is_absolute()
    ):
        raise _invalid(field, "an absolute path without SSH expansion tokens or control characters")
    return Path(value)


def _boolean(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise _invalid(field, "a boolean")
    return value


def _peer(name: str, raw: object, field: str) -> Peer:
    if NAME.fullmatch(name) is None:
        raise _invalid(field, "a peer with a valid machine name")
    table = _table(raw, field)
    _unknown_keys(table, PEER_KEYS, field)
    user, port = table.get("user"), table.get("port")
    if not isinstance(user, str) or SSH_USER.fullmatch(user) is None:
        raise _invalid(f"{field}.user", "an SSH user name")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= PORT_LIMIT:
        raise _invalid(f"{field}.port", f"an integer between 1 and {PORT_LIMIT}")
    return Peer(
        name,
        user,
        _addresses(table.get("addresses"), f"{field}.addresses"),
        port,
        _ssh_file(table.get("identity_file"), f"{field}.identity_file"),
        _ssh_file(table.get("known_hosts_file"), f"{field}.known_hosts_file"),
        _boolean(table.get("allow_wake", False), f"{field}.allow_wake"),
        _boolean(table.get("allow_interrupt", False), f"{field}.allow_interrupt"),
    )


def _trusted_install_uids(value: object, field: str) -> frozenset[int]:
    try:
        return trusted_installer_uids(value)
    except ValueError as error:
        raise CallboardError(f"{field}: {error}", code="invalid_config") from error


def _federation(value: object, path: Path) -> Federation:
    field = f"{path}: federation"
    table = _table(value, field)
    _unknown_keys(table, FEDERATION_KEYS, field)
    machine = table.get("machine")
    if not isinstance(machine, str) or NAME.fullmatch(machine) is None:
        raise _invalid(f"{field}.machine", "a valid machine name")
    peers = _table(table.get("peers", {}), f"{field}.peers")
    if machine in peers:
        raise CallboardError(
            f"{field}.peers: '{machine}' is the local machine", code="invalid_config"
        )
    return Federation(
        machine,
        tuple(_peer(name, peer, f"{field}.peers.{name!r}") for name, peer in sorted(peers.items())),
        _trusted_install_uids(
            table.get("trusted_install_users", []), f"{field}.trusted_install_users"
        ),
    )


def _float_in_range(value: object, field: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise _invalid(field, f"a number from {low:g} to {high:g}")
    return float(value)


def _dir_paths(value: object, field: str, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or (not allow_empty and not value):
        expected = "a list of paths" if allow_empty else "a non-empty list of paths"
        raise _invalid(field, expected)
    paths: list[str] = []
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or not item.isprintable()
            or item != item.strip()
            or not (item == "~" or item.startswith("~/") or Path(item).is_absolute())
        ):
            raise _invalid(field, "absolute or ~/ paths without control characters")
        paths.append(item)
    return tuple(paths)


def _skip_harnesses(value: object, field: str) -> tuple[AutojoinHarness, ...]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or item not in AUTOJOIN_HARNESSES for item in value)
        or len(value) != len(set(value))
    ):
        allowed = ", ".join(sorted(AUTOJOIN_HARNESSES))
        raise _invalid(field, f"a non-empty list of distinct harnesses ({allowed})")
    return tuple(cast("AutojoinHarness", item) for item in value)


def _skip_rule(raw: object, field: str) -> AutojoinSkipRule:
    table = _table(raw, field)
    _unknown_keys(table, AUTOJOIN_SKIP_KEYS, field)
    harnesses = (
        _skip_harnesses(table["harnesses"], f"{field}.harnesses") if "harnesses" in table else ()
    )
    env = table.get("env")
    if "env" in table and (not isinstance(env, str) or ENV_NAME.fullmatch(env) is None):
        raise _invalid(f"{field}.env", "an environment variable name")
    env_value = table.get("env_value")
    if "env_value" in table:
        if env is None:
            raise CallboardError(f"{field}.env_value requires env", code="invalid_config")
        if not isinstance(env_value, str):
            raise _invalid(f"{field}.env_value", "a string")
    regex = table.get("cwd_name_regex")
    if "cwd_name_regex" in table:
        if (
            not isinstance(regex, str)
            or not regex
            or len(regex) > MAX_SKIP_REGEX_LENGTH
            or not regex.isprintable()
        ):
            raise _invalid(f"{field}.cwd_name_regex", "a non-empty regular expression")
        try:
            re.compile(regex)
        except re.error as error:
            raise CallboardError(
                f"{field}.cwd_name_regex is not a valid regex: {error}", code="invalid_config"
            ) from error
    cwd_paths = (
        _dir_paths(table["cwd_paths"], f"{field}.cwd_paths", allow_empty=False)
        if "cwd_paths" in table
        else ()
    )
    note = table.get("note")
    if "note" in table and (
        not isinstance(note, str)
        or not note.strip()
        or len(note) > MAX_SKIP_NOTE_LENGTH
        or not note.isprintable()
    ):
        raise _invalid(f"{field}.note", "a non-empty single-line string")
    if not harnesses and env is None and regex is None and not cwd_paths:
        raise CallboardError(
            f"{field} must set at least one of harnesses, env, cwd_name_regex or cwd_paths",
            code="invalid_config",
        )
    return AutojoinSkipRule(
        harnesses=harnesses,
        env=env if isinstance(env, str) else None,
        env_value=env_value if isinstance(env_value, str) else None,
        cwd_name_regex=regex if isinstance(regex, str) else None,
        cwd_paths=cwd_paths,
        note=note if isinstance(note, str) else None,
    )


def _local_handle(value: object, field: str) -> str:
    if not isinstance(value, str) or NAME.fullmatch(value) is None or value in BROADCASTS:
        raise _invalid(field, "a nonreserved local handle")
    return value


def _local_handles(value: object, field: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or any(
            not isinstance(item, str) or NAME.fullmatch(item) is None or item in BROADCASTS
            for item in value
        )
        or len(value) != len(set(value))
    ):
        raise CallboardError(
            f"{field} must be a list of distinct nonreserved local handles",
            code="invalid_config",
        )
    return tuple(value)


def _local_group_name(value: object, field: str) -> str:
    if not isinstance(value, str) or NAME.fullmatch(value) is None:
        raise _invalid(field, "a local group name")
    return value


def _away_group_ring_rule(raw: object, field: str) -> AwayGroupRingRule:
    table = _table(raw, field)
    _unknown_keys(table, AWAY_GROUP_RING_KEYS, field)
    sender = _local_handle(table.get("sender"), f"{field}.sender")
    group = _local_group_name(table.get("group"), f"{field}.group")
    recipient = _local_handle(table.get("recipient"), f"{field}.recipient")
    if sender == recipient:
        raise CallboardError(f"{field}: sender and recipient must differ", code="invalid_config")
    return AwayGroupRingRule(sender=sender, group=group, recipient=recipient)


def _away(value: object, path: Path) -> AwayConfig:
    field = f"{path}: away"
    table = _table(value, field)
    _unknown_keys(table, AWAY_KEYS, field)
    raw_rules = table.get("allow_group_rings", [])
    if not isinstance(raw_rules, list):
        raise _invalid(f"{field}.allow_group_rings", "a list of tables")
    rules = tuple(
        _away_group_ring_rule(entry, f"{field}.allow_group_rings[{index}]")
        for index, entry in enumerate(raw_rules)
    )
    if len(rules) != len(set(rules)):
        raise CallboardError(
            f"{field}.allow_group_rings must not contain duplicate rules",
            code="invalid_config",
        )
    return AwayConfig(allow_group_rings=rules)


def _autojoin(value: object, path: Path) -> AutojoinConfig:
    field = f"{path}: autojoin"
    table = _table(value, field)
    _unknown_keys(table, AUTOJOIN_KEYS, field)
    raw_skip = table.get("skip", [])
    if not isinstance(raw_skip, list):
        raise _invalid(f"{field}.skip", "a list of tables")
    return AutojoinConfig(
        enabled=_boolean(table.get("enabled", True), f"{field}.enabled"),
        timeout=_float_in_range(
            table.get("timeout", DEFAULT_AUTOJOIN_TIMEOUT),
            f"{field}.timeout",
            MIN_AUTOJOIN_TIMEOUT,
            MAX_AUTOJOIN_TIMEOUT,
        ),
        wait_seconds=_float_in_range(
            table.get("wait_seconds", DEFAULT_AUTOJOIN_WAIT),
            f"{field}.wait_seconds",
            0.0,
            MAX_AUTOJOIN_WAIT,
        ),
        poll_interval=_float_in_range(
            table.get("poll_interval", DEFAULT_AUTOJOIN_POLL),
            f"{field}.poll_interval",
            MIN_AUTOJOIN_POLL,
            MAX_AUTOJOIN_POLL,
        ),
        project_group=_boolean(table.get("project_group", True), f"{field}.project_group"),
        exclude_group_paths=_dir_paths(
            table.get("exclude_group_paths", []), f"{field}.exclude_group_paths", allow_empty=True
        ),
        end_away=_boolean(table.get("end_away", True), f"{field}.end_away"),
        skip=tuple(
            _skip_rule(entry, f"{field}.skip[{index}]") for index, entry in enumerate(raw_skip)
        ),
    )


def _parse_config(text: str | None, path: Path) -> ConfigDocument:
    try:
        raw: dict[str, object] = tomllib.loads(text or "")
    except tomllib.TOMLDecodeError as error:
        raise CallboardError(f"cannot read {path}: {error}", code="invalid_config") from error
    _unknown_keys(raw, KEYS, str(path))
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
    federation = _federation(raw["federation"], path) if "federation" in raw else None
    autojoin = _autojoin(raw["autojoin"], path) if "autojoin" in raw else AutojoinConfig()
    away = _away(raw["away"], path) if "away" in raw else AwayConfig()
    reclaim = _local_handles(raw.get("auto_reclaim_handles", []), f"{path}: auto_reclaim_handles")
    config = Config(
        max_attachment_bytes=limit,
        ping_command=tuple(command),
        security=parse_security(security, path),
        federation=federation,
        auto_reclaim_handles=reclaim,
        autojoin=autojoin,
        away=away,
    )
    return ConfigDocument(text, "security" in raw, config)


def read_config(path: Path) -> ConfigDocument:
    return _parse_config(_read_text(path), path)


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


def _toml_values(fields: Mapping[str, object]) -> str:
    encoded = ((key, json.dumps(value, ensure_ascii=False)) for key, value in fields.items())
    return "".join(f"{key} = {value}\n" for key, value in encoded).replace("\x7f", r"\u007f")


def _with_security(document: ConfigDocument, values: str) -> str:
    base = document.text or ""
    has_header = in_security = False
    if document.has_security:
        retained: list[str] = []
        for statement, parsed in _statements(base):
            if statement.lstrip().startswith("["):
                if in_security:
                    retained.append(values)
                in_security = "security" in parsed
                has_header |= in_security
                retained.append(statement)
            elif "security" in parsed or (in_security and parsed):
                retained.append(_inline_comment(statement))
            else:
                retained.append(statement)
        base = "".join(retained)
    if has_header and not in_security:
        return base
    if base and not base.endswith("\n"):
        base += "\n"
    if not has_header:
        separator = "\n" if base and not base.endswith(("\n\n", "\r\n\r\n")) else ""
        base += f"{separator}[security]\n"
    return base + values


def write_security(path: Path, previous: ConfigDocument, fields: Mapping[str, object]) -> None:
    parse_security(fields, path)
    text = _with_security(previous, _toml_values(fields))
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


def load_receiver_config(path: Path) -> Config:
    try:
        return _parse_config(read_protected_config(path), path).config
    except (OSError, ValueError) as error:
        raise CallboardError(f"cannot read {path}: {error}", code="invalid_config") from error
