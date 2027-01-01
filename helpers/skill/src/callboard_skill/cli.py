import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from pathlib import Path

from flyrail import Agent, Bundle, OperationStatus, StoreBusy

from callboard_skill.installs import (
    Install,
    change,
    chosen,
    chosen_source,
    find,
    planned,
    recorded,
    state,
)
from callboard_skill.loadout import HARNESSES, home_folder, select
from callboard_skill.source import BUNDLE_ID, SkillError, packaged_skill

SYNC = "next: run `loadout sync --global`; your agents see the change only after that"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="callboard-skill",
        description="Install callboard's bundled agent skill and keep it current.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version(BUNDLE_ID)}")
    source = argparse.ArgumentParser(add_help=False)
    source.add_argument(
        "--site-packages",
        type=Path,
        metavar="DIR",
        help="the site-packages folder of the callboard to take the skill from",
    )
    dry = argparse.ArgumentParser(add_help=False)
    dry.add_argument("--dry-run", action="store_true", help="show what would change, then stop")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    install = commands.add_parser(
        "install",
        parents=[source, dry],
        help="put the skill into a skills folder or a Loadout source",
        usage="%(prog)s [options] (DIR | --loadout SOURCE --harness NAME [--harness NAME ...])",
    )
    where = install.add_mutually_exclusive_group(required=True)
    where.add_argument(
        "path", type=Path, nargs="?", metavar="DIR", help="the folder that holds the skills"
    )
    where.add_argument(
        "--loadout", metavar="SOURCE", help="a source that your global Loadout setup declares"
    )
    install.add_argument(
        "--harness",
        action="append",
        default=[],
        choices=[str(agent) for agent in HARNESSES],
        help="with --loadout: an agent that gets the skill; repeatable",
    )
    commands.add_parser("status", parents=[source], help="list the installs and their state")
    update = commands.add_parser(
        "update", parents=[source, dry], help="bring one install to the packaged skill"
    )
    remove = commands.add_parser("remove", parents=[dry], help="remove one install")
    for command in (update, remove):
        command.add_argument("path", type=Path, metavar="DIR", help="a folder from status")
    return parser


def _state(env: Mapping[str, str]) -> Path:
    data_home = env.get("XDG_DATA_HOME")
    base = Path(data_home) if data_home else home_folder(env) / ".local" / "share"
    if not base.is_absolute():
        raise SkillError(f"XDG_DATA_HOME must be an absolute path; got '{base}'")
    return base / "callboard-skill"


def _dry_run(install: Install, bundle: Bundle | None, env: Mapping[str, str]) -> int:
    print(planned(install, bundle, env) or "  no file would change")
    print("dry run; nothing was changed")
    return 0


def _put(install: Install, args: argparse.Namespace, env: Mapping[str, str]) -> int:
    bundle = packaged_skill(args.site_packages)
    if args.dry_run:
        return _dry_run(install, bundle, env)
    unchanged = change(install, bundle, env, print) is OperationStatus.UNCHANGED
    verb = "already current" if unchanged else "installed"
    print(f"{verb}: callboard {bundle.version} skill at {install.skill}")
    if install.registration is not None:
        print(SYNC)
    elif not unchanged:
        print("next: start a new agent session to load it")
    return 0


def _remove(install: Install, args: argparse.Namespace, env: Mapping[str, str]) -> int:
    if args.dry_run:
        return _dry_run(install, None, env)
    change(install, None, env, print)
    print(f"removed: {install.skill}")
    print(SYNC if install.registration else "running agent sessions keep it until they end")
    return 0


def _install(folder: Path, args: argparse.Namespace, env: Mapping[str, str]) -> Install:
    if args.loadout is None:
        return chosen(folder, args.path)
    harnesses = tuple(Agent(name) for name in dict.fromkeys(args.harness))
    registration, _ = select(env, args.loadout, harnesses)
    return chosen_source(folder, registration)


def _status(folder: Path, site_packages: Path | None) -> int:
    installs, problems = recorded(folder)
    for problem in problems:
        print(f"callboard-skill: {problem}", file=sys.stderr)
    if not installs and not problems:
        print("nothing installed")
        return 0
    try:
        bundle = packaged_skill(site_packages)
    except SkillError as error:
        bundle = None
        print(f"callboard-skill: {error}", file=sys.stderr)
    observations = [install.observe() for install in installs]
    states = [state(observation, bundle) for observation in observations]
    for install, observation, text in zip(installs, observations, states, strict=True):
        through = f"  ({install.registration})" if install.registration else ""
        print(f"{install.folder}  {observation.version or '-'}  {text}{through}")
    return int(bool(problems) or any(text != "current" for text in states))


def _execute(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    folder = _state(env)
    match args.command:
        case "install":
            return _put(_install(folder, args, env), args, env)
        case "status":
            return _status(folder, args.site_packages)
        case "update":
            return _put(find(folder, args.path), args, env)
        case "remove":
            return _remove(find(folder, args.path), args, env)
        case unknown:
            raise ValueError(f"unknown command '{unknown}'")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "install" and bool(args.harness) != (args.loadout is not None):
        parser.error("--loadout and --harness go together")
    try:
        return _execute(args, os.environ)
    except StoreBusy:
        print("callboard-skill: another callboard-skill is changing this folder", file=sys.stderr)
    except (SkillError, OSError, ValueError) as error:
        print(f"callboard-skill: {error}", file=sys.stderr)
    except KeyboardInterrupt:
        print("callboard-skill: interrupted; see callboard-skill status", file=sys.stderr)
        return 130
    return 1
