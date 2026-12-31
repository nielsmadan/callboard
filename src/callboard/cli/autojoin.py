import argparse

from callboard.autojoin import (
    AutojoinGroup,
    AutojoinOptions,
    AutojoinResult,
    format_hook_output,
    run_autojoin,
)
from callboard.cli.context import settings
from callboard.cli.presentation import emit
from callboard.errors import CallboardError
from callboard.jsonout import ok_payload
from callboard.models import Runtime


def _group_json(group: AutojoinGroup | None) -> dict[str, object] | None:
    if group is None:
        return None
    return {"name": group.name, "conversation": group.conversation, "status": group.status}


def _result_payload(result: AutojoinResult) -> dict[str, object]:
    return ok_payload(
        {
            "outcome": result.outcome,
            "handle": result.handle,
            "route": result.route,
            "existing": result.existing,
            "away_ended": result.away_ended,
            "group": _group_json(result.group),
            "reason": result.reason,
            "note": result.note,
        },
        result.warnings,
    )


def autojoin(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None:
        raise CallboardError(
            "autojoin does not take --as; it joins the session it runs in", code="usage"
        )
    try:
        config = settings(runtime)
    except CallboardError as error:
        if error.code not in {"invalid_config", "invalid_environment"} or args.json:
            raise
        note = f"invalid configuration ({error}); startup autojoin did not run."
        print(format_hook_output(note, args.harness))
        return 0
    options = AutojoinOptions(
        harness=args.harness,
        cwd=args.cwd,
        join_group=False if args.no_group else None,
        end_away=False if args.no_back else None,
        wait_seconds=args.wait,
        timeout=args.timeout,
    )
    result = run_autojoin(runtime, config, options)
    if args.json:
        emit(_result_payload(result), [], json_mode=True)
        return 0
    print(format_hook_output(result.note, args.harness))
    return 0
