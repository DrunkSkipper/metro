"""`build_provider` picks the class by the config's wire — a `BaseProvider` either way (2026-12-18: the user,
"provider should be a generalized class - with anthropic/openai specializations"); the Anthropic-only knobs
stay on that wire, an OpenAI-compatible endpoint needs no key, and the config refuses a wire metro does not
speak."""

from __future__ import annotations

from pathlib import Path

import pytest

from metro.app import build_provider
from metro.config import Config, ConfigError, ProviderConfig
from metro.provider import AnthropicProvider, BaseProvider, OpenAIProvider


async def test_build_provider_picks_the_class_by_the_wire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZAI_API_KEY", "sk-test-zai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    anthropic = build_provider(Config())
    assert type(anthropic) is AnthropicProvider and isinstance(anthropic, BaseProvider)
    assert anthropic.api_version == "2023-06-01" and anthropic.auth == "bearer" and anthropic.key == "sk-test-zai"
    await anthropic.close()
    cfg = Config(provider="ollama")
    local = build_provider(cfg)
    assert type(local) is OpenAIProvider and isinstance(local, BaseProvider)
    assert local.key == "" and local.auth == "bearer" and local.api_version is None and local.base_url == "http://127.0.0.1:11434/v1"
    assert local.messages_path == "/chat/completions" and local.models_path == "/models"
    assert cfg.active_provider().effort == ""  # the wire's knob, off by default: `reasoning_effort` is not sent
    await local.close()


def test_a_wire_metro_does_not_speak_is_refused(tmp_path: Path) -> None:
    """`[providers.x] wire` names a wire metro knows — at the dataclass, so a bad default cannot be built, and at
    the config file's merge (`apply_toml`), so a typo is named with its table; an empty `effort` is none sent, a
    word that is not a level is refused."""
    from metro.config import apply_toml

    with pytest.raises(ConfigError, match=r"\[providers\.x\] wire must be one of"):
        ProviderConfig(name="x", wire="grpc")
    with pytest.raises(ConfigError, match=r"\[providers\.x\] wire must be one of"):
        apply_toml(Config(), {"providers": {"x": {"wire": "grpc"}}})
    local = apply_toml(Config(), {"providers": {"o": {"wire": "openai", "effort": ""}}, "provider": "o"})
    assert local.active_provider().wire == "openai" and local.active_provider().effort == ""
    with pytest.raises(ConfigError, match="effort must be one of"):
        apply_toml(Config(), {"providers": {"o": {"wire": "openai", "effort": "furious"}}})


async def test_the_cap_goes_under_the_name_the_server_takes() -> None:
    """ollama ignores `max_completion_tokens` — 2,862 completion tokens under a cap of 300, the cut stream
    saying `stop` (recorded 2026-12-19) — and honours `max_tokens`: its built-in entry sends the older name,
    every other OpenAI-wire provider the API's; a third name is refused."""
    from metro.config import apply_toml
    from metro.types import user_message

    def cap(provider: OpenAIProvider) -> dict[str, int]:
        params = provider._params(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=300)
        return {k: v for k, v in params.items() if k.startswith("max_")}

    local = build_provider(Config(provider="ollama"))
    mine = OpenAIProvider(base_url="http://x/v1")
    assert cap(local) == {"max_tokens": 300} and cap(mine) == {"max_completion_tokens": 300}
    await local.close()
    await mine.close()
    with pytest.raises(ConfigError, match=r"\[providers\.o\] max_tokens_name must be one of"):
        apply_toml(Config(), {"providers": {"o": {"wire": "openai", "max_tokens_name": "num_predict"}}})


async def test_a_shadow_forces_the_verdict_s_json_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`auto_mode_shadow_json` (the user, 2026-12-19: "enable shadow model, go with qwen3:4b with json"): the shadow's
    own provider carries the verdict's schema and asks for no thinking; with the mode off it is sent as it is; a
    shadow on another wire is said and left alone. The key is read from the config file too, or the setting is
    silently dropped."""
    from types import SimpleNamespace

    from conftest import FakeProvider

    from metro.app import attach_shadow
    from metro.auto_mode import VERDICT_SCHEMA, AutoModeClassifier
    from metro.config import apply_toml
    from metro.permissions import PermissionPolicy

    monkeypatch.setenv("ZAI_API_KEY", "sk-test-zai")
    policy = PermissionPolicy()
    policy.auto = AutoModeClassifier(FakeProvider([]), "glm-flash")
    loop = SimpleNamespace(_record_shadow=lambda row: None)

    async def shadow(cfg: Config, notes: list[str]) -> BaseProvider | None:
        provider = attach_shadow(cfg, policy, None, loop=loop, notes=notes)
        return provider

    notes: list[str] = []
    forced = await shadow(Config(auto_mode_shadow="ollama", auto_mode_shadow_json=True), notes)
    local = policy.auto.shadow
    assert notes == [] and local is not None and local.model == "qwen3:4b" and local.timeout == 120.0
    assert local.provider is forced and forced is not None
    assert forced.json_schema == VERDICT_SCHEMA and forced.utility_effort == "none"
    assert forced.temperature == 0.0  # pinned (2026-12-21): a verdict that flips between runs measures nothing
    await forced.close()
    plain = await shadow(Config(auto_mode_shadow="ollama"), notes)
    assert plain is not None and plain.json_schema is None and plain.utility_effort == "low"  # the mode off: as sent
    await plain.close()
    elsewhere: list[str] = []
    remote = await shadow(Config(auto_mode_shadow="zai", auto_mode_shadow_json=True), elsewhere)
    assert remote is not None and remote.json_schema is None and policy.auto.shadow is not local
    assert elsewhere == ["auto-mode shadow: zai is not on the openai wire — auto_mode_shadow_json does nothing there"]
    await remote.close()
    read = apply_toml(Config(), {"auto_mode_shadow": "ollama", "auto_mode_shadow_json": True})
    assert read.auto_mode_shadow == "ollama" and read.auto_mode_shadow_json is True  # the config file's word
