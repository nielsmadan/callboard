import os
import sys
from collections.abc import Mapping, Sequence

from callboard.errors import CallboardError
from callboard.jsonout import error_payload, render


def emit(payload: Mapping[str, object], lines: Sequence[str], *, json_mode: bool) -> None:
    if json_mode:
        print(render(payload))
    else:
        for line in lines:
            print(line)


def diagnostic(text: str, *, stamp: str | None = None) -> None:
    if stamp is None:
        print(f"callboard: {text}", file=sys.stderr)
        return
    for line in text.splitlines() or [""]:
        print(f"callboard: {stamp} {line}", file=sys.stderr)


def report_error(error: CallboardError, *, json_mode: bool, stamp: str | None = None) -> None:
    for warning in error.warnings:
        diagnostic(warning, stamp=stamp)
    if json_mode:
        print(render(error_payload(error)))
    else:
        diagnostic(str(error), stamp=stamp)


def silence_stdout() -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())
    os.close(devnull)
