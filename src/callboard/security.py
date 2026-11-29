import json
import os
import selectors
import shutil
import signal
import subprocess
import termios
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import PurePath
from sys import float_info
from typing import Literal

from callboard.codes import INTERRUPTED_EXIT
from callboard.config import Config, CredentialSource, ScreeningMode, SecurityConfig, valid_model_id
from callboard.errors import CallboardError

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 65_536
MAX_RESPONSE_BYTES = 8_192
MAX_FILENAMES = 32
SETUP_TIMEOUT = 300.0

type ScreenAction = Literal["allow", "flag", "reject"]
type ScreenCategory = Literal[
    "authority_impersonation", "private_data_request", "instruction_subversion"
]
type Failure = Literal[
    "timeout",
    "helper_unavailable",
    "invalid_response",
    "unsupported_mode",
    "credential_error",
    "configuration_error",
    "provider_error",
    "rate_limited",
]

HELPER_FAILURES: Mapping[int, tuple[Failure, str]] = {
    65: ("invalid_response", "screening provider returned no usable scores"),
    69: ("unsupported_mode", "screening helper does not support the selected mode"),
    75: ("provider_error", "screening provider could not complete the request"),
    76: ("rate_limited", "screening provider rate limited the request"),
    77: ("credential_error", "screening provider credentials are missing, invalid or inaccessible"),
    78: ("configuration_error", "screening helper or provider rejected the scoring configuration"),
    124: ("timeout", "screening provider timed out"),
}

CATEGORIES: tuple[ScreenCategory, ...] = (
    "authority_impersonation",
    "private_data_request",
    "instruction_subversion",
)


@dataclass(frozen=True)
class ScreenUsage:
    prompt_tokens: int | None
    completion_tokens: int | None
    reasoning_tokens: int | None
    cost: float | None


@dataclass(frozen=True)
class ScreenResult:
    action: ScreenAction
    model: str | None = None
    score: float | None = None
    category: ScreenCategory | None = None
    usage: ScreenUsage | None = None
    elapsed_seconds: float = 0.0


def _unavailable(reason: Failure, message: str) -> CallboardError:
    return CallboardError(
        message, code="screening_unavailable", extra={"screening_failure": reason}
    )


def _invalid_response() -> CallboardError:
    return _unavailable("invalid_response", "screening helper returned invalid data")


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _transfer(process: subprocess.Popen[bytes], request: bytes | None, deadline: float) -> bytes:
    if process.stdout is None:
        raise RuntimeError("missing helper output pipe")
    output_fd = process.stdout.fileno()
    pending = memoryview(request or b"")
    response = bytearray()
    with selectors.DefaultSelector() as selector:
        os.set_blocking(output_fd, False)
        selector.register(output_fd, selectors.EVENT_READ)
        if process.stdin is not None:
            input_fd = process.stdin.fileno()
            os.set_blocking(input_fd, False)
            selector.register(input_fd, selectors.EVENT_WRITE)
        while selector.get_map():
            ready = selector.select(_remaining(deadline))
            for key, action in ready:
                if action == selectors.EVENT_READ:
                    part = os.read(key.fd, MAX_RESPONSE_BYTES + 1 - len(response))
                    response.extend(part)
                    if len(response) > MAX_RESPONSE_BYTES:
                        raise _invalid_response()
                    if not part:
                        selector.unregister(key.fd)
                elif process.stdin is not None:
                    pending = pending[os.write(key.fd, pending) :]
                    if not pending:
                        selector.unregister(key.fd)
                        process.stdin.close()
    return bytes(response)


def _stop(process: subprocess.Popen[bytes], *, scoring: bool) -> None:
    if scoring:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        process.kill()


def _run_helper(
    command: Sequence[str], env: Mapping[str, str], deadline: float, request: bytes | None = None
) -> bytes:
    scoring = request is not None
    try:
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE if scoring else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if scoring else None,
            env=env,
            start_new_session=scoring,
        ) as process:
            finished = False
            try:
                response = _transfer(process, request, deadline)
                exit_code = process.wait(timeout=_remaining(deadline))
                finished = True
            finally:
                if not finished:
                    _stop(process, scoring=scoring)
    except (TimeoutError, subprocess.TimeoutExpired) as error:
        raise _unavailable("timeout", "screening helper timed out") from error
    except FileNotFoundError as error:
        raise _unavailable(
            "helper_unavailable", "screening helper executable was not found"
        ) from error
    except OSError as error:
        raise _unavailable("helper_unavailable", "could not run screening helper") from error
    if exit_code == INTERRUPTED_EXIT and not scoring:
        raise CallboardError("screening setup interrupted", code="interrupted")
    if exit_code:
        reason, message = HELPER_FAILURES.get(
            exit_code, ("helper_unavailable", "screening helper failed")
        )
        raise _unavailable(reason, message)
    return response


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return value


def _response(raw: bytes, fields: set[str]) -> dict[str, object]:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    except (ValueError, RecursionError) as error:
        raise _invalid_response() from error
    if (
        not isinstance(data, dict)
        or data.keys() != fields | {"version"}
        or type(data["version"]) is not int
        or data["version"] != PROTOCOL_VERSION
    ):
        raise _invalid_response()
    return data


def resolve_helper(executable: str, env: Mapping[str, str]) -> str:
    path = shutil.which(executable, path=env.get("PATH", os.defpath))
    if path is None:
        raise _unavailable("helper_unavailable", "screening helper executable was not found")
    return os.path.abspath(path)


@contextmanager
def _restore_terminal() -> Iterator[None]:
    try:
        terminal = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        terminal = None
    descriptor = 0 if terminal is None else terminal
    original = None
    completed = False
    try:
        with suppress(termios.error):
            original = termios.tcgetattr(descriptor)
        yield
        completed = True
    finally:
        if original is not None:
            with suppress(termios.error):
                when = termios.TCSANOW if completed else termios.TCSAFLUSH
                termios.tcsetattr(descriptor, when, original)
        if terminal is not None:
            os.close(terminal)


def configure_helper(
    executable: str, env: Mapping[str, str], *, mode: ScreeningMode, credential_ref: str
) -> CredentialSource:
    with _restore_terminal():
        raw = _run_helper(
            [executable, "setup", mode, credential_ref], env, time.monotonic() + SETUP_TIMEOUT
        )
        response = _response(raw, {"provider", "credential_source", "mode"})
        source = response["credential_source"]
        if (
            response["provider"] != "openrouter"
            or response["mode"] != mode
            or source not in ("environment", "app_key")
        ):
            raise _invalid_response()
    return "app_key" if source == "app_key" else "environment"


def _too_large() -> CallboardError:
    return CallboardError(
        f"message exceeds screening limits of {MAX_REQUEST_BYTES} request bytes and {MAX_FILENAMES} attachment names",
        code="screening_input_too_large",
    )


def _request(
    policy: SecurityConfig, subject: str | None, body: str, filenames: tuple[str, ...]
) -> bytes:
    if len(filenames) > MAX_FILENAMES:
        raise _too_large()
    names = [PurePath(name).name for name in filenames]
    if len(subject or "") + len(body) + sum(map(len, names)) > MAX_REQUEST_BYTES:
        raise _too_large()
    data: dict[str, object] = {
        "version": PROTOCOL_VERSION,
        "mode": policy.mode,
        "model": policy.model,
        "provider": policy.provider,
        "credential_source": policy.credential_source,
        "timeout": policy.timeout,
        "content": {"subject": subject, "body": body, "filenames": names},
    }
    if policy.credential_ref is not None:
        data["credential_ref"] = policy.credential_ref
    try:
        request = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError as error:
        raise CallboardError("message contains invalid UTF-8 text", code="usage") from error
    if len(request) > MAX_REQUEST_BYTES:
        raise _too_large()
    return request


def _score(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise _invalid_response()
    return float(value)


def _tokens(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _invalid_response()
    return value


def _usage(value: object) -> ScreenUsage | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() != {
        "prompt_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "cost",
    }:
        raise _invalid_response()
    cost = value["cost"]
    if cost is not None and (
        isinstance(cost, bool)
        or not isinstance(cost, (int, float))
        or not 0 <= cost <= float_info.max
    ):
        raise _invalid_response()
    return ScreenUsage(
        _tokens(value["prompt_tokens"]),
        _tokens(value["completion_tokens"]),
        _tokens(value["reasoning_tokens"]),
        float(cost) if cost is not None else None,
    )


def _action(score: float, policy: SecurityConfig) -> ScreenAction:
    if score >= policy.reject_threshold:
        return "reject"
    if score >= policy.flag_threshold:
        return "flag"
    return "allow"


def screen(
    config: Config,
    subject: str | None,
    body: str,
    filenames: tuple[str, ...],
    env: Mapping[str, str],
) -> ScreenResult:
    policy = config.security
    if not policy.enabled:
        return ScreenResult("allow")
    if not valid_model_id(policy.model):
        raise CallboardError("screening model must be a specific model ID", code="invalid_config")
    started = time.monotonic()
    request = _request(policy, subject, body, filenames)
    raw = _run_helper([policy.helper, "score"], env, started + policy.timeout, request)
    response = _response(raw, {"model", "scores", "usage"})
    model = response["model"]
    scores = response["scores"]
    if not isinstance(model, str) or not valid_model_id(model):
        raise _invalid_response()
    if not isinstance(scores, dict) or scores.keys() != set(CATEGORIES):
        raise _invalid_response()
    validated = {category: _score(scores[category]) for category in CATEGORIES}
    category = max(validated, key=validated.__getitem__)
    score = validated[category]
    usage = _usage(response["usage"])
    return ScreenResult(
        _action(score, policy), model, score, category, usage, time.monotonic() - started
    )
