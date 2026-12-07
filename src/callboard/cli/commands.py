import argparse
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timedelta

from callboard.bellhop_client import Caller
from callboard.cli.context import active_caller, bellhop, settings
from callboard.cli.presentation import diagnostic, emit
from callboard.conversations import canonical_id, set_archived
from callboard.errors import CallboardError
from callboard.identity import (
    identity_source,
    live_routes,
    require_human,
    route_of,
    session_routes,
    validate_handle,
    verified_routes,
    whoami,
)
from callboard.jsonout import ok_payload
from callboard.models import BellhopSession, Participant, ParticipantKind, Runtime
from callboard.paths import store_path
from callboard.refs import parse_conversation_id
from callboard.store import (
    PeerSnapshot,
    PruneCandidate,
    Session,
    join_participant,
    open_readonly,
    open_store,
    participant,
    participants,
    peer_snapshot,
    pin_machine,
    prune_candidates,
    prune_participants,
    read_transaction,
)

INACTIVITY = timedelta(days=7)


def describe(member: Participant) -> str:
    if member.route:
        return f"route {member.route}"
    return "human, no route" if member.kind == "human" else "no route"


def _session(bell: Caller) -> BellhopSession:
    try:
        return whoami(bell)
    except CallboardError as error:
        if error.code != "not_in_session":
            raise
        raise CallboardError(
            f"{error}; if you are a person at a terminal, run: callboard join <handle> --human",
            code="not_in_session",
        ) from error


def _checked(
    session: BellhopSession | None, previous: Participant | None, runtime: Runtime
) -> Session:
    if session is not None:
        return Session(session_routes(session), session_id=session.session_id)
    if previous is None or previous.kind != "agent" or not previous.route:
        return Session()
    try:
        check = verified_routes if previous.pruned_at is not None else live_routes
        return Session(live_routes=check(bellhop(runtime, settings(runtime))))
    except CallboardError as error:
        return Session(unknown=str(error))


def join(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle:
        raise CallboardError(
            "join does not take --as; it joins the session it runs in", code="usage"
        )
    env = runtime.env
    handle = validate_handle(args.handle)
    kind: ParticipantKind = "human" if args.human else "agent"
    session = None if args.human else _session(bellhop(runtime, settings(runtime)))
    route = None if session is None else route_of(session)
    with closing(open_store(store_path(env))) as conn:
        previous = participant(conn, handle, include_pruned=True)
        checked = _checked(session, previous, runtime)
        outcome = join_participant(conn, handle, kind, route, runtime.clock(), checked)
    current, previous = outcome.current, outcome.previous
    rebound = previous is not None and (previous.kind, previous.route) != (
        current.kind,
        current.route,
    )
    notices = [
        *(
            f"moved this session from '{other}' to '{handle}' ({describe(current)})"
            for other in outcome.displaced
        ),
        *(
            [f"rebound '{handle}' from {describe(previous)} to {describe(current)}"]
            if previous is not None and rebound
            else []
        ),
    ]
    for notice in notices:
        diagnostic(notice)
    payload = ok_payload(
        {
            "participant": _participant_json(current),
            "previous": None if previous is None else _participant_json(previous),
            "displaced": list(outcome.displaced),
        },
        notices,
    )
    emit(payload, [f"joined as {handle} ({describe(current)})"], json_mode=args.json)
    return 0


def _caller(
    conn: sqlite3.Connection, args: argparse.Namespace, bell: Caller, now: str
) -> tuple[str | None, list[str]]:
    try:
        return active_caller(conn, args.as_handle, bell, now).handle, []
    except CallboardError as error:
        if error.code == "identity_not_found":
            return None, []
        if error.code in {"identity_ambiguous", "hls_unavailable", "bellhop_failed"}:
            return None, [str(error)]
        raise


def _participant_json(member: Participant) -> dict[str, object]:
    return {
        "handle": member.handle,
        "kind": member.kind,
        "route": member.route,
        "created_at": member.created_at,
    }


def _who_lines(members: Sequence[Participant], you: str | None) -> list[str]:
    rows = [("", "handle", "kind", "route")] + [
        ("*" if member.handle == you else "", member.handle, member.kind, member.route or "-")
        for member in members
    ]
    widths = [max(len(row[index]) for row in rows) for index in range(3)]
    return [
        "  ".join(
            [*(cell.ljust(width) for cell, width in zip(row[:3], widths, strict=True)), row[3]]
        )
        for row in rows
    ]


def _source_line(source: str | None) -> list[str]:
    if source == "--as":
        return ["* is you through --as"]
    if source == "CALLBOARD_AS":
        return ["* is you through $CALLBOARD_AS; unset it if this is not you"]
    return []


def _peer_json(peer: PeerSnapshot) -> dict[str, object]:
    return {
        "name": peer.peer,
        "last_refresh": peer.last_refresh,
        "participants": [
            {"handle": f"{peer.peer}/{entry.handle}", "kind": entry.kind} for entry in peer.roster
        ],
    }


def _peer_lines(peer: PeerSnapshot) -> list[str]:
    refresh = f"last refresh {peer.last_refresh}" if peer.last_refresh else "never refreshed"
    return [
        f"peer {peer.peer} ({refresh})",
        *(f"  {peer.peer}/{entry.handle}  {entry.kind}" for entry in peer.roster),
    ]


def who(args: argparse.Namespace, runtime: Runtime) -> int:
    env = runtime.env
    config = settings(runtime)
    federation = config.federation
    with closing(open_store(store_path(env))) as conn:
        you, warnings = _caller(conn, args, bellhop(runtime, config), runtime.clock())
        if federation is not None:
            pin_machine(conn, federation.machine)
        with read_transaction(conn):
            members = participants(conn)
            peers = (
                [peer_snapshot(conn, peer.name) for peer in federation.peers] if federation else []
            )
    for warning in warnings:
        diagnostic(warning)
    source = identity_source(args.as_handle, env) if you else None
    payload = ok_payload(
        {
            "you": you,
            "you_from": source,
            "participants": [_participant_json(member) for member in members],
        },
        warnings,
    )
    if federation is not None:
        payload["peers"] = [_peer_json(peer) for peer in peers]
    local = "local " if peers else ""
    lines = (
        [*_who_lines(members, you), *_source_line(source)]
        if members
        else [f"no {local}participants yet; run: callboard join <handle>"]
    )
    for peer in peers:
        lines.extend(["", *_peer_lines(peer)])
    emit(payload, lines, json_mode=args.json)
    return 0


def prune(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None:
        raise CallboardError("prune does not take --as", code="usage")
    now = runtime.clock()
    cutoff = (datetime.fromisoformat(now) - INACTIVITY).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = store_path(runtime.env)
    candidates: list[PruneCandidate] = []
    snapshot = open_readonly(path)
    if snapshot is not None:
        with closing(snapshot):
            candidates = prune_candidates(snapshot, cutoff)
    routes = (
        verified_routes(bellhop(runtime, settings(runtime)))
        if any(candidate.route for candidate in candidates)
        else frozenset()
    )
    eligible = [candidate for candidate in candidates if candidate.route not in routes]
    if eligible and not args.dry_run:
        with closing(open_store(path)) as conn:
            eligible = prune_participants(conn, eligible, now)
    fields = {
        "dry_run": args.dry_run,
        "cutoff": cutoff,
        "participants": [
            {"handle": candidate.handle, "last_active_at": candidate.last_active_at}
            for candidate in eligible
        ],
    }
    action = "would prune" if args.dry_run else "pruned"
    noun = "participant" if len(eligible) == 1 else "participants"
    lines = [f"{action} {len(eligible)} {noun}"] + [
        f"{candidate.handle}  {candidate.last_active_at}" for candidate in eligible
    ]
    emit(ok_payload(fields), lines, json_mode=args.json)
    return 0


def _set_archived(args: argparse.Namespace, runtime: Runtime, *, archived: bool) -> int:
    verb = "archive" if archived else "restore"
    if not args.as_handle:
        raise CallboardError(f"{verb} needs --as HUMAN", code="usage")
    shown = parse_conversation_id(args.conversation_id)
    with closing(open_store(store_path(runtime.env))) as conn:
        require_human(conn, args.as_handle, verb)
        conversation_id = canonical_id(conn, shown)
        set_archived(conn, conversation_id, archived=archived)
    payload = ok_payload({"conversation_id": conversation_id, "archived": archived})
    emit(payload, [f"{verb}d {conversation_id}"], json_mode=args.json)
    return 0


def archive(args: argparse.Namespace, runtime: Runtime) -> int:
    return _set_archived(args, runtime, archived=True)


def restore(args: argparse.Namespace, runtime: Runtime) -> int:
    return _set_archived(args, runtime, archived=False)
