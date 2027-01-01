import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from flyrail import Agent, LoadoutDestination, LoadoutLocation, LoadoutSetup, discover_loadout

from callboard_skill.source import SkillError

HARNESSES = tuple(sorted(agent for agent in Agent if agent is not Agent.COPILOT))


@dataclass(frozen=True, slots=True)
class Registration:
    location: LoadoutLocation
    harnesses: tuple[Agent, ...]

    def __str__(self) -> str:
        names = ", ".join(self.harnesses)
        source, profile = self.location.source_name, self.location.profile
        return f"Loadout source '{source}', profile '{profile}', for {names}"


def home_folder(env: Mapping[str, str]) -> Path:
    return Path(env["HOME"]) if env.get("HOME") else Path.home()


def _setup(env: Mapping[str, str]) -> LoadoutSetup:
    discovery = discover_loadout(home_folder(env), env=env)
    if discovery.setup is not None:
        return discovery.setup
    if discovery.diagnostic is not None:
        raise SkillError(f"{discovery.diagnostic.message}: {discovery.diagnostic.path}")
    raise SkillError(f"no global Loadout setup; {discovery.registry} is missing")


def select(
    env: Mapping[str, str], source: str, harnesses: tuple[Agent, ...]
) -> tuple[Registration, LoadoutDestination]:
    setup = _setup(env)
    declared = [item.name for item in setup.sources]
    if source not in declared:
        names = ", ".join(declared) or "none"
        raise SkillError(f"no Loadout source '{source}'; declared: {names}")
    destination = setup.select(source, harnesses)
    return Registration(destination.location, destination.harnesses), destination


def reselect(env: Mapping[str, str], registration: Registration) -> LoadoutDestination:
    recorded = registration.location
    _, destination = select(env, recorded.source_name, registration.harnesses)
    now = destination.location
    if now != recorded:
        same_places = (now.root, now.source_path) == (recorded.root, recorded.source_path)
        first = "" if same_places else "If you moved that folder, move it back first. "
        raise SkillError(
            f"Loadout now uses profile '{now.profile}' of {now.root} with source "
            f"'{now.source_name}' at {now.source_path}, but this skill was installed through "
            f"profile '{recorded.profile}' of {recorded.root} with that source at "
            f"{recorded.source_path}. {first}Run remove, then install it again"
        )
    return destination


def encode(registration: Registration) -> bytes:
    location = registration.location
    record = {
        "root": str(location.root),
        "profile": location.profile,
        "source": location.source_name,
        "path": str(location.source_path),
        "harnesses": [str(agent) for agent in registration.harnesses],
    }
    return json.dumps(record).encode()


def decode(data: bytes) -> Registration:
    try:
        record = json.loads(data)
        location = LoadoutLocation(
            Path(record["root"]), record["profile"], record["source"], Path(record["path"])
        )
        return Registration(location, tuple(Agent(name) for name in record["harnesses"]))
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"not a Loadout record: {error!r}") from error
