from pathlib import Path

import pytest

from callboard.config import Config, load_config
from callboard.errors import CallboardError

APP_KEY_REF = "a" * 32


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
