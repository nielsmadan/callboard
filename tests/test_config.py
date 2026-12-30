from pathlib import Path
from types import SimpleNamespace

import pytest

from callboard.config import (
    AutojoinConfig,
    AutojoinSkipRule,
    AwayConfig,
    AwayGroupRingRule,
    Config,
    Federation,
    Peer,
    load_config,
    load_receiver_config,
    read_config,
    write_security,
)
from callboard.errors import CallboardError

APP_KEY_REF = "a" * 32
PEER_SETTINGS = """user = "agent-runner"
addresses = ["studio.local", "192.0.2.1", "2001:db8::1"]
port = 2222
identity_file = "/demo/dedicated key"
known_hosts_file = "/demo/pins"
"""


def test_legacy_config_leaves_screening_disabled(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    assert load_config(path) == Config()
    path.write_text('max_attachment_bytes = 123\nping_command = ["custom-bell", "--fast"]\n')
    assert load_config(path) == Config(123, ("custom-bell", "--fast"))


def test_screening_config_loads_model_credential_and_policy(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[security]\nenabled = true\nmode = "decisions"\nmodel = "test/specific-scorer"\n'
        f'credential_source = "app_key"\ncredential_ref = "{APP_KEY_REF}"\n'
        "timeout = 1.25\nflag_threshold = 0.2\nreject_threshold = 0.8\n"
    )
    policy = load_config(path).security
    assert (policy.enabled, policy.mode, policy.model) == (
        True,
        "decisions",
        "test/specific-scorer",
    )
    assert (policy.provider, policy.credential_source, policy.credential_ref, policy.helper) == (
        "openrouter",
        "app_key",
        APP_KEY_REF,
        "callboard-camlock",
    )
    assert (policy.timeout, policy.flag_threshold, policy.reject_threshold) == (1.25, 0.2, 0.8)


@pytest.mark.parametrize(
    "model", ["openai/gpt-4.1-nano-2025-04-14", "poolside/laguna-s-2.1:free:nitro"]
)
def test_config_accepts_concrete_models_with_revisions_and_serving_variants(
    tmp_path: Path, model: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[security]\nenabled = true\nmode = "llm"\nmodel = "{model}"\n')
    assert load_config(path).security.model == model


@pytest.mark.parametrize(
    "model",
    [
        "openrouter/auto",
        "openrouter/auto-code",
        "openrouter/auto-beta",
        "openrouter/bodybuilder",
        "OPENROUTER/FREE:nitro",
        "openrouter/fusion",
        "openrouter/fusion-flash",
        "openrouter/pareto-code",
        "typesafe/jev-router",
        "nvidia/switchyard",
        "openai/auto",
        "~anthropic/claude-opus-latest",
        "openai/gpt-4.1-nano:online",
        "openai/gpt-4.1-nano:nitro:online:exacto",
        "openai/gpt-4@preset/example",
        "@preset/example",
    ],
)
def test_config_rejects_model_routers_and_tool_selectors(tmp_path: Path, model: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[security]\nenabled = true\nmode = "llm"\nmodel = "{model}"\n')
    with pytest.raises(CallboardError, match="model must be a specific model ID") as caught:
        load_config(path)
    assert caught.value.code == "invalid_config"


@pytest.mark.parametrize(
    ("text", "diagnostic"),
    [
        ("security = true\n", "security must be a table"),
        ('[security]\nmode = "llm"\n', "enabled must be true or false"),
        ('[security]\nenabled = "true"\n', "enabled must be true or false"),
        ("[security]\nenabled = true\n", "mode must be llm or decisions"),
        ('[security]\nenabled = true\nmode = "llm"\n', "model must be a specific model ID"),
        ("[security]\nenabled = false\nunknown = true\n", "unknown security key 'unknown'"),
        ('[security]\nenabled = false\nprovider = "other"\n', "provider must be openrouter"),
        (
            '[security]\nenabled = false\ncredential_source = "literal_key"\n',
            "credential_source must be environment or app_key",
        ),
        (
            '[security]\nenabled = false\ncredential_source = "app_key"\n',
            "credential_ref must be set",
        ),
        (
            '[security]\nenabled = false\ncredential_source = "app_key"\ncredential_ref = "../../key"\n',
            "credential_ref must be set",
        ),
        (
            f'[security]\nenabled = false\ncredential_ref = "{APP_KEY_REF}"\n',
            "credential_ref requires an app key",
        ),
        ('[security]\nenabled = false\nhelper = ["command"]\n', "helper must name one executable"),
        ('[security]\nenabled = false\nhelper = "bin/helper"\n', "helper must name one executable"),
        ("[security]\nenabled = false\ntimeout = nan\n", "timeout must be a number"),
        ("[security]\nenabled = false\ntimeout = 0\n", "timeout must be a number"),
        ("[security]\nenabled = false\ntimeout = 60\n", "timeout must be a number"),
        ("[security]\nenabled = false\nflag_threshold = true\n", "flag_threshold must be a number"),
        (
            "[security]\nenabled = false\nflag_threshold = 0.8\nreject_threshold = 0.8\n",
            "thresholds must satisfy 0 < flag_threshold < reject_threshold < 1",
        ),
        ("[security]\nenabled = false\nreject_threshold = 1.0\n", "thresholds must satisfy"),
    ],
)
def test_malformed_screening_settings_raise_invalid_config(
    tmp_path: Path, text: str, diagnostic: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(CallboardError) as caught:
        load_config(path)
    assert caught.value.code == "invalid_config"
    assert diagnostic in str(caught.value)


def test_config_loads_federation_and_preserves_address_order(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        'max_attachment_bytes = 123\nping_command = ["bellhop-test"]\n'
        '[federation]\nmachine = "laptop"\n'
        f"[federation.peers.studio]\n{PEER_SETTINGS}"
        "allow_wake = true\nallow_interrupt = false\n"
        f"[federation.peers.office]\n{PEER_SETTINGS}"
    )
    assert load_config(config) == Config(
        123,
        ("bellhop-test",),
        federation=Federation(
            "laptop",
            (
                Peer(
                    "office",
                    "agent-runner",
                    ("studio.local", "192.0.2.1", "2001:db8::1"),
                    2222,
                    Path("/demo/dedicated key"),
                    Path("/demo/pins"),
                ),
                Peer(
                    "studio",
                    "agent-runner",
                    ("studio.local", "192.0.2.1", "2001:db8::1"),
                    2222,
                    Path("/demo/dedicated key"),
                    Path("/demo/pins"),
                    allow_wake=True,
                ),
            ),
        ),
    )


def test_config_resolves_trusted_installer_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        '[federation]\nmachine = "laptop"\ntrusted_install_users = ["deploy", "installer"]\n'
    )
    accounts = {"deploy": SimpleNamespace(pw_uid=1700), "installer": SimpleNamespace(pw_uid=1701)}
    monkeypatch.setattr("callboard.trusted_paths.pwd.getpwnam", accounts.__getitem__)
    assert load_config(config).federation == Federation("laptop", (), frozenset({1700, 1701}))

    accounts.pop("installer")
    with pytest.raises(
        CallboardError, match="trusted_install_users: unknown local account 'installer'"
    ) as caught:
        load_config(config)
    assert caught.value.code == "invalid_config"


@pytest.mark.parametrize("security_first", [False, True])
def test_security_setup_preserves_federation_settings(tmp_path: Path, security_first: bool) -> None:
    path = tmp_path / "config.toml"
    federation = (
        '[federation]\nmachine = "laptop" # preserve machine\n'
        f"[federation.peers.studio]\n{PEER_SETTINGS}"
    )
    security = "[security]\nenabled = false # preserve policy comment\n"
    path.write_text(security + federation if security_first else federation + security)
    previous = read_config(path)
    write_security(path, previous, {"enabled": True, "mode": "llm", "model": "test/model"})

    updated = load_receiver_config(path)
    assert updated == load_config(path)
    assert updated.security.enabled
    assert updated.federation == previous.config.federation
    assert federation in path.read_text()
    assert "# preserve policy comment" in path.read_text()


@pytest.mark.parametrize(
    ("source", "field"),
    [
        ("federation = true", "federation must be a table"),
        ("[federation]", "federation.machine"),
        ('[federation]\nmachine = "Studio"', "federation.machine"),
        ('[federation]\nmachine = "laptop"\npeers = []', "federation.peers"),
        (
            '[federation]\nmachine = "laptop"\ntrusted_install_users = "deploy"',
            "federation.trusted_install_users",
        ),
        (
            '[federation]\nmachine = "laptop"\ntrusted_install_users = [1]',
            "federation.trusted_install_users",
        ),
        ('[federation]\nmachine = "laptop"\nextra = true', "unknown key 'extra'"),
        ('[federation]\nmachine = "laptop"\n[federation.peers.laptop]', "is the local machine"),
        ('[federation]\nmachine = "laptop"\n[federation.peers."bad/name"]', "valid machine name"),
        ('[federation]\nmachine = "laptop"\n[federation.peers]\nstudio = 4', "must be a table"),
    ],
)
def test_invalid_federation_config_is_rejected(tmp_path: Path, source: str, field: str) -> None:
    config = tmp_path / "config.toml"
    config.write_text(source)
    with pytest.raises(CallboardError) as caught:
        load_config(config)
    assert (caught.value.code, caught.value.exit_code) == ("invalid_config", 2)
    assert field in str(caught.value)


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ('user = "agent-runner"', 'user = "-o"', ".user"),
        ('user = "agent-runner"', "", ".user"),
        ("2222", "true", ".port"),
        ("2222", "65536", ".port"),
        ("2222", "0", ".port"),
        ('"/demo/pins"', '"relative/pins"', ".known_hosts_file"),
        ('"/demo/pins"', '"/demo/%h"', ".known_hosts_file"),
        ('"/demo/pins"', '"/demo/${PINS}"', ".known_hosts_file"),
        ('"/demo/dedicated key"', '"/demo/key\\n"', ".identity_file"),
        ('["studio.local", "192.0.2.1", "2001:db8::1"]', "[]", ".addresses"),
        ('"studio.local"', '"studio.local:22"', ".addresses"),
        ('"studio.local"', '"-oProxyCommand=anything"', ".addresses"),
        ('"studio.local"', '"192.0.2.1"', ".addresses"),
        ('"studio.local"', "false", ".addresses"),
        ("port = 2222", 'port = 2222\nallow_wake = "false"', ".allow_wake"),
        ("port = 2222", "port = 2222\nallow_interrupt = 1", ".allow_interrupt"),
        ("port = 2222", 'port = 2222\nproxy = "command"', "unknown key 'proxy'"),
    ],
)
def test_invalid_peer_config_is_rejected(tmp_path: Path, old: str, new: str, field: str) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        '[federation]\nmachine = "laptop"\n[federation.peers.studio]\n'
        + PEER_SETTINGS.replace(old, new)
    )
    with pytest.raises(CallboardError) as caught:
        load_config(config)
    assert (caught.value.code, caught.value.exit_code) == ("invalid_config", 2)
    assert field in str(caught.value)


def test_auto_reclaim_config_round_trips_through_security_editor(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('auto_reclaim_handles = ["sample-desk"]\n')
    original = read_config(path)
    assert original.config.auto_reclaim_handles == ("sample-desk",)
    write_security(path, original, {"enabled": False})
    assert load_config(path).auto_reclaim_handles == ("sample-desk",)


@pytest.mark.parametrize(
    "value",
    ['"desk"', '["all"]', '["here"]', '["peer/desk"]', '["desk*"]', '["desk", "desk"]', "[1]"],
)
def test_invalid_auto_reclaim_config_fails(value: str, tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"auto_reclaim_handles = {value}\n")
    with pytest.raises(CallboardError) as caught:
        load_config(path)
    assert caught.value.code == "invalid_config"


def test_autojoin_config_loads_settings_and_round_trips_through_security_editor(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "[autojoin]\n"
        "enabled = true\n"
        "timeout = 15.0\n"
        "wait_seconds = 4.5\n"
        "poll_interval = 0.25\n"
        "project_group = true\n"
        'exclude_group_paths = ["~/scratch", "/opt/external"]\n'
        "end_away = false\n\n"
        "[[autojoin.skip]]\n"
        'harnesses = ["codex"]\n'
        'env = "MANUAL_STARTUP"\n'
        'env_value = "1"\n'
        'note = "Join manually."\n\n'
        "[[autojoin.skip]]\n"
        'cwd_name_regex = "worker-[0-9a-f]{32}"\n'
        'cwd_paths = ["~/managed"]\n'
        'note = "Managed externally."\n'
    )
    loaded = load_config(path)
    assert loaded.autojoin == AutojoinConfig(
        enabled=True,
        timeout=15.0,
        wait_seconds=4.5,
        poll_interval=0.25,
        project_group=True,
        exclude_group_paths=("~/scratch", "/opt/external"),
        end_away=False,
        skip=(
            AutojoinSkipRule(
                harnesses=("codex",),
                env="MANUAL_STARTUP",
                env_value="1",
                note="Join manually.",
            ),
            AutojoinSkipRule(
                cwd_name_regex="worker-[0-9a-f]{32}",
                cwd_paths=("~/managed",),
                note="Managed externally.",
            ),
        ),
    )
    original = read_config(path)
    write_security(path, original, {"enabled": False})
    assert load_config(path).autojoin == loaded.autojoin


@pytest.mark.parametrize(
    ("source", "fragment"),
    [
        ("autojoin = true\n", "autojoin must be a table"),
        ("[autojoin]\nunknown = 1\n", "unknown key 'unknown'"),
        ('[autojoin]\nenabled = "yes"\n', "autojoin.enabled"),
        ("[autojoin]\ntimeout = 0.1\n", "autojoin.timeout"),
        ("[autojoin]\ntimeout = 60\n", "autojoin.timeout"),
        ("[autojoin]\nwait_seconds = -1\n", "autojoin.wait_seconds"),
        ("[autojoin]\nwait_seconds = true\n", "autojoin.wait_seconds"),
        ("[autojoin]\npoll_interval = 0.01\n", "autojoin.poll_interval"),
        ("[autojoin]\nproject_group = 1\n", "autojoin.project_group"),
        ("[autojoin]\nend_away = 0\n", "autojoin.end_away"),
        ('[autojoin]\nexclude_group_paths = ["relative/path"]\n', "exclude_group_paths"),
        ('[autojoin]\nexclude_group_paths = "not-a-list"\n', "exclude_group_paths"),
        ("[autojoin]\nskip = {}\n", "autojoin.skip"),
        ("[[autojoin.skip]]\n", "must set at least one"),
        ('[[autojoin.skip]]\nunknown = "x"\n', "unknown key 'unknown'"),
        ("[[autojoin.skip]]\nharnesses = []\n", "harnesses"),
        ('[[autojoin.skip]]\nharnesses = ["unknown"]\n', "harnesses"),
        ('[[autojoin.skip]]\nharnesses = ["codex", "codex"]\n', "harnesses"),
        ('[[autojoin.skip]]\nenv = "1BAD"\n', "env"),
        ('[[autojoin.skip]]\nenv_value = "1"\n', "env_value requires env"),
        ('[[autojoin.skip]]\nenv = "OK"\nenv_value = 1\n', "env_value"),
        ('[[autojoin.skip]]\ncwd_name_regex = "[unclosed"\n', "not a valid regex"),
        ('[[autojoin.skip]]\ncwd_name_regex = ""\n', "cwd_name_regex"),
        ('[[autojoin.skip]]\ncwd_paths = ["relative"]\n', "cwd_paths"),
        ('[[autojoin.skip]]\nenv = "OK"\nnote = "line1\\nline2"\n', "note"),
        ('[[autojoin.skip]]\nenv = "OK"\nnote = "   "\n', "note"),
    ],
)
def test_invalid_autojoin_config_is_rejected(tmp_path: Path, source: str, fragment: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(source)
    with pytest.raises(CallboardError) as caught:
        load_config(path)
    assert (caught.value.code, caught.value.exit_code) == ("invalid_config", 2)
    assert fragment in str(caught.value)


def test_away_allow_group_rings_loads_and_round_trips_through_security_editor(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "[[away.allow_group_rings]]\n"
        'sender = "bridge"\n'
        'group = "topic"\n'
        'recipient = "helper"\n\n'
        "[[away.allow_group_rings]]\n"
        'sender = "bridge"\n'
        'group = "triage"\n'
        'recipient = "worker-2"\n'
    )
    loaded = load_config(path)
    assert loaded.away == AwayConfig(
        allow_group_rings=(
            AwayGroupRingRule(sender="bridge", group="topic", recipient="helper"),
            AwayGroupRingRule(sender="bridge", group="triage", recipient="worker-2"),
        )
    )
    original = read_config(path)
    write_security(path, original, {"enabled": False})
    assert load_config(path).away == loaded.away


@pytest.mark.parametrize(
    ("source", "fragment"),
    [
        ("away = true\n", "away must be a table"),
        ("[away]\nunknown = 1\n", "unknown key 'unknown'"),
        ("[away]\nallow_group_rings = {}\n", "away.allow_group_rings"),
        ('[[away.allow_group_rings]]\ngroup = "topic"\nrecipient = "helper"\n', ".sender"),
        ('[[away.allow_group_rings]]\nsender = "bridge"\nrecipient = "helper"\n', ".group"),
        ('[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "topic"\n', ".recipient"),
        (
            (
                '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "topic"\n'
                'recipient = "helper"\nextra = true\n'
            ),
            "unknown key 'extra'",
        ),
        (
            '[[away.allow_group_rings]]\nsender = "all"\ngroup = "topic"\nrecipient = "helper"\n',
            ".sender",
        ),
        (
            (
                '[[away.allow_group_rings]]\nsender = "peer/bridge"\ngroup = "topic"\n'
                'recipient = "helper"\n'
            ),
            ".sender",
        ),
        (
            (
                '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "group:topic"\n'
                'recipient = "helper"\n'
            ),
            ".group",
        ),
        (
            (
                '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "peer/topic"\n'
                'recipient = "helper"\n'
            ),
            ".group",
        ),
        (
            '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "topic"\nrecipient = "here"\n',
            ".recipient",
        ),
        (
            (
                '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "topic"\n'
                'recipient = "peer/helper"\n'
            ),
            ".recipient",
        ),
        (
            (
                '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "topic"\n'
                'recipient = "bridge"\n'
            ),
            "sender and recipient must differ",
        ),
        (
            (
                '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "topic"\n'
                'recipient = "helper"\n\n'
                '[[away.allow_group_rings]]\nsender = "bridge"\ngroup = "topic"\n'
                'recipient = "helper"\n'
            ),
            "duplicate rules",
        ),
    ],
)
def test_invalid_away_config_is_rejected(tmp_path: Path, source: str, fragment: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(source)
    with pytest.raises(CallboardError) as caught:
        load_config(path)
    assert (caught.value.code, caught.value.exit_code) == ("invalid_config", 2)
    assert fragment in str(caught.value)
