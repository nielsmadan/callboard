import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from pathlib import Path

from flyrail import OperationStatus, StoreBusy

from callboard_skill.installs import Install, chosen, find, put, recorded, state, take_away
from callboard_skill.source import BUNDLE_ID, SkillError, packaged_skill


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
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    install = commands.add_parser(
        "install", parents=[source], help="put the skill into a skills folder"
    )
    install.add_argument("path", type=Path, metavar="DIR", help="the folder that holds the skills")
    commands.add_parser("status", parents=[source], help="list the installs and their state")
    update = commands.add_parser(
        "update", parents=[source], help="bring one install to the packaged skill"
    )
    remove = commands.add_parser("remove", help="remove one install")
    for command in (update, remove):
        command.add_argument("path", type=Path, metavar="DIR", help="a folder from status")
    return parser


def _state(env: Mapping[str, str]) -> Path:
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    base = Path(env["XDG_DATA_HOME"]) if env.get("XDG_DATA_HOME") else home / ".local" / "share"
    if not base.is_absolute():
        raise SkillError(f"XDG_DATA_HOME must be an absolute path; got '{base}'")
    return base / "callboard-skill"


def _put(install: Install, site_packages: Path | None) -> int:
    bundle = packaged_skill(site_packages)
    unchanged = put(install, bundle) is OperationStatus.UNCHANGED
    verb = "already current" if unchanged else "installed"
    print(f"{verb}: callboard {bundle.version} skill at {install.skill}")
    if not unchanged:
        print("next: start a new agent session to load it")
    return 0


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
        print(f"{install.folder}  {observation.version or '-'}  {text}")
    return int(bool(problems) or any(text != "current" for text in states))


def _execute(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    folder = _state(env)
    match args.command:
        case "install":
            return _put(chosen(folder, args.path), args.site_packages)
        case "status":
            return _status(folder, args.site_packages)
        case "update":
            return _put(find(folder, args.path), args.site_packages)
        case "remove":
            install = find(folder, args.path)
            take_away(install)
            print(f"removed: {install.skill}")
            print("running agent sessions keep it until they end")
            return 0
        case unknown:
            raise ValueError(f"unknown command '{unknown}'")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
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
