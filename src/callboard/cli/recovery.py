import argparse
from contextlib import closing
from dataclasses import asdict

from callboard.bellhop_client import caller_for
from callboard.cli.context import settings
from callboard.jsonout import ok_payload, render
from callboard.models import Runtime
from callboard.paths import store_path
from callboard.recovery import DEADLINE_SECONDS, Listing, decode_cursor, listing
from callboard.store import open_readonly

BUSY_SECONDS = 0.5


def recovery_candidates(args: argparse.Namespace, runtime: Runtime) -> int:
    cursor = None if args.cursor is None else decode_cursor(args.cursor)
    config = settings(runtime)
    caller = caller_for(config.ping_command, runtime.env, min(DEADLINE_SECONDS, runtime.deadline))
    conn = open_readonly(store_path(runtime.env), BUSY_SECONDS)
    found = Listing()
    if conn is not None:
        with closing(conn):
            found = listing(
                conn,
                caller,
                config.federation,
                now=runtime.clock(),
                cursor=cursor,
                limit=args.limit,
            )
    fields: dict[str, object] = {
        "candidates": [asdict(item) for item in found.candidates],
        "next_cursor": found.next_cursor,
        "incomplete": found.incomplete,
        "skipped": [asdict(item) for item in found.skipped],
    }
    print(render(ok_payload(fields, found.warnings)))
    return 0
