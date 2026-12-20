import argparse
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta

from callboard.bellhop_client import Caller
from callboard.cli.context import (
    active_caller,
    as_caller,
    bellhop,
    draft_of,
    screen_text,
    settings,
)
from callboard.cli.presentation import diagnostic, emit
from callboard.cli.rendering import (
    LISTED_TEXT_LIMIT,
    away_json,
    away_reminder,
    away_status,
    conversation_count,
    unread_summary,
)
from callboard.conversations import canonical_id, clean_text, set_archived
from callboard.errors import CallboardError
from callboard.identity import (
    identity_source,
    join_whoami,
    live_routes,
    native_route,
    reclaimable,
    require_human,
    route_of,
    session_routes,
    validate_handle,
    verified_routes,
)
from callboard.jsonout import ok_payload
from callboard.mentions import BROADCASTS
from callboard.models import (
    AWAY_NOTE_LIMIT,
    MAX_AWAY,
    STAMP,
    Away,
    BellhopSession,
    Participant,
    ParticipantKind,
    Runtime,
)
from callboard.paths import store_path
from callboard.ping import refresh
from callboard.receipts import inbox as inbox_of
from callboard.refs import parse_conversation_id
from callboard.store import (
    PeerSnapshot,
    PruneCandidate,
    Session,
    away_of,
    binding_guard,
    check_route_replacement,
    claim_native_session,
    end_away,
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
    reclaim_binding_is_active,
    route_binding,
    route_conflict,
    set_away,
)

INACTIVITY = timedelta(days=7)


def describe(member: Participant) -> str:
    if member.route:
        return f"route {member.route}"
    return "human, no route" if member.kind == "human" else "no route"


def _session(bell: Caller) -> tuple[BellhopSession, str | None]:
    try:
        return join_whoami(bell)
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


def _claim_native(args: argparse.Namespace, runtime: Runtime, handle: str) -> int:
    session, harness = join_whoami(bellhop(runtime, settings(runtime)))
    route = native_route(session, harness)
    if route is None or route != args.native_session:
        raise CallboardError(
            "bellhop did not return a usable report matching the requested unnamed native session",
            code="identity_not_found",
        )
    with closing(open_store(store_path(runtime.env))) as conn:
        current = claim_native_session(conn, handle, route, runtime.clock(), handle in BROADCASTS)
    emit(
        ok_payload({"participant": _participant_json(current), "previous": None, "displaced": []}),
        [f"joined as {handle} ({describe(current)})"],
        json_mode=args.json,
    )
    return 0


def join(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle:
        raise CallboardError(
            "join does not take --as; it joins the session it runs in", code="usage"
        )
    env = runtime.env
    handle = validate_handle(args.handle)
    if args.native_session is not None:
        return _claim_native(args, runtime, handle)
    config = settings(runtime)
    kind: ParticipantKind = "human" if args.human else "agent"
    caller = None if args.human else bellhop(runtime, config)
    session, claimant_harness = (None, None) if caller is None else _session(caller)
    route = None if session is None else route_of(session)
    reclaim_route: str | None = None
    reclaim_revision: int | None = None
    if kind == "agent":
        path = store_path(env)
        try:
            readonly = open_readonly(path)
        except ValueError as error:
            raise CallboardError(
                f"cannot read store {path}: {error}", code="store_unavailable"
            ) from error
        binding: tuple[ParticipantKind | None, str | None] = (None, None)
        active = False
        revision: int | None = None
        provenance: str | None = None
        if readonly is not None:
            with closing(readonly), read_transaction(readonly):
                binding = route_binding(readonly, handle)
                if handle in config.auto_reclaim_handles:
                    active = reclaim_binding_is_active(readonly, handle)
                    revision, provenance = binding_guard(readonly, handle)
        if binding[0] == "human":
            raise CallboardError(
                f"handle '{handle}' is taken by a human; pick another handle", code="handle_taken"
            )
        if binding[0] is None and handle in BROADCASTS:
            raise CallboardError(
                f"handle '{handle}' is reserved for @{handle} mentions; pick another handle",
                code="usage",
            )
        eligible = (
            args.replace_route is None
            and handle in config.auto_reclaim_handles
            and active
            and binding[0] == "agent"
            and binding[1] is not None
            and binding[1] != route
            and revision is not None
            and provenance == binding[1]
            and session is not None
            and caller is not None
            and claimant_harness is not None
        )
        if (
            eligible
            and caller is not None
            and session is not None
            and binding[1] is not None
            and claimant_harness is not None
        ):
            if reclaimable(caller, handle, binding[1], session, claimant_harness):
                reclaim_route = binding[1]
                reclaim_revision = revision
            else:
                try:
                    refreshed = open_readonly(path)
                except ValueError as error:
                    raise CallboardError(
                        f"cannot read store {path}: {error}", code="store_unavailable"
                    ) from error
                current_route = None
                if refreshed is not None:
                    with closing(refreshed):
                        _, current_route = route_binding(refreshed, handle)
                raise route_conflict(handle, route, current_route, None)
        check_route_replacement(handle, kind, route, binding, reclaim_route or args.replace_route)
    with closing(open_store(store_path(env))) as conn:
        previous = participant(conn, handle, include_pruned=True)
        if previous is None and handle in BROADCASTS:
            raise CallboardError(
                f"handle '{handle}' is reserved for @{handle} mentions; pick another handle",
                code="usage",
            )
        checked = _checked(session, previous, runtime)
        checked = replace(
            checked,
            replace_route=args.replace_route,
            reclaim_route=reclaim_route,
            reclaim_revision=reclaim_revision,
            native_route=native_route(session, claimant_harness),
        )
        outcome = join_participant(conn, handle, kind, route, runtime.clock(), checked)
    current, previous = outcome.current, outcome.previous
    notices = [
        *(
            f"moved this session from '{other}' to '{handle}' ({describe(current)})"
            for other in outcome.displaced
        ),
        *(
            [f"rebound '{handle}' from {describe(previous)} to {describe(current)}"]
            if previous is not None and outcome.rebound
            else []
        ),
        *([f"'{handle}' is no longer away"] if outcome.ended_away else []),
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


def _away_lines(absent: dict[str, Away], you: str | None) -> list[str]:
    return [
        away_reminder(item)
        if handle == you
        else f"{handle} is {away_status(item, LISTED_TEXT_LIMIT)}"
        for handle, item in absent.items()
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
    now = runtime.clock()
    with closing(open_store(store_path(env))) as conn:
        you, warnings = _caller(conn, args, bellhop(runtime, config), now)
        if federation is not None:
            pin_machine(conn, federation.machine)
        with read_transaction(conn):
            members = participants(conn)
            absent = away_of(conn, [member.handle for member in members], now)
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
            "participants": [
                {**_participant_json(member), "away": away_json(absent.get(member.handle))}
                for member in members
            ],
        },
        warnings,
    )
    if federation is not None:
        payload["peers"] = [_peer_json(peer) for peer in peers]
    local = "local " if peers else ""
    lines = (
        [*_who_lines(members, you), *_source_line(source), *_away_lines(absent, you)]
        if members
        else [f"no {local}participants yet; run: callboard join <handle>"]
    )
    for peer in peers:
        lines.extend(["", *_peer_lines(peer)])
    emit(payload, lines, json_mode=args.json)
    return 0


def _until(args: argparse.Namespace, now: str) -> str | None:
    duration: timedelta | None = args.duration
    moment: datetime | None = args.until
    if duration is not None:
        return (datetime.fromisoformat(now) + duration).strftime(STAMP)
    if moment is None:
        return None
    until = moment.strftime(STAMP)
    if until <= now:
        raise CallboardError(f"--until {until} is not in the future", code="usage")
    if datetime.fromisoformat(until) - datetime.fromisoformat(now) > MAX_AWAY:
        raise CallboardError(f"--until {until} is more than a year away", code="usage")
    return until


def away(args: argparse.Namespace, runtime: Runtime) -> int:
    note = clean_text(args.note, "away note", AWAY_NOTE_LIMIT)
    now = runtime.clock()
    until = _until(args, now)
    config = settings(runtime)
    with as_caller(args, runtime, bellhop(runtime, config)) as (conn, caller):
        state = Away(caller.handle, note, until, now)
        if note is not None and config.security.enabled:
            attempt = draft_of(f"away:{caller.handle}", caller.handle, note, None, runtime)
            screen_text(conn, attempt, [], config, runtime, "away note")
        set_away(conn, state)
    ends = "until it ends or you run" if until else "until you run"
    line = f"{caller.handle} is {away_status(state)}; your rings are held {ends}: callboard back"
    emit(ok_payload({"away": away_json(state)}), [line], json_mode=args.json)
    return 0


def back(args: argparse.Namespace, runtime: Runtime) -> int:
    now = runtime.clock()
    bell = bellhop(runtime, settings(runtime))
    with as_caller(args, runtime, bell) as (conn, caller):
        ended = end_away(conn, caller.handle, now)
        warnings = refresh(conn, "recipient", caller.handle, bell, now)
        with read_transaction(conn):
            entries = inbox_of(conn, caller.handle)
    for warning in warnings:
        diagnostic(warning)
    status = "is back" if ended else "was not away"
    payload = ok_payload(
        {
            "handle": caller.handle,
            "was_away": ended is not None,
            "unread": sum(entry.unread for entry in entries),
            "unread_conversations": conversation_count(entries),
        },
        warnings,
    )
    emit(payload, [f"{caller.handle} {status}; {unread_summary(entries)}"], json_mode=args.json)
    return 0


def prune(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None:
        raise CallboardError("prune does not take --as", code="usage")
    now = runtime.clock()
    cutoff = (datetime.fromisoformat(now) - INACTIVITY).strftime(STAMP)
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
