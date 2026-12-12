from __future__ import annotations

import pytest


@pytest.fixture
def provider_parser_module(load_module) -> pytest.ModuleType:
    return load_module("src.provider_parser")


@pytest.mark.parametrize(
    "host, expected",
    [
        ("api.minimaxi.com", "minimax"),
        ("api.minimax.io", "minimax"),
        ("token-plan-sgp.xiaomimimo.com", "xiaomi"),
        ("api.anthropic.com", "anthropic"),
        ("openrouter.ai", "openrouter"),
        ("api.openai.com", "openai"),
        ("api.github.com", "github"),
        ("my-resource.openai.azure.com", "azure"),
        ("generativelanguage.googleapis.com", "google"),
        ("bedrock-runtime.us-east-1.amazonaws.com", "aws"),
        # Unknown hosts are shown as the host itself.
        ("free.codesonline.dev", "free.codesonline.dev"),
        ("gw.example.com", "gw.example.com"),
    ],
)
def test_host_name(provider_parser_module, host, expected):
    assert provider_parser_module.host_name(host) == expected


def _fields(provider, base_url=None, name=None):
    return {
        "provider": provider,
        "base_url": base_url,
        "base_url_provider": name,
        "base_url_source": "client" if base_url else None,
    }


@pytest.mark.parametrize(
    "agent, attributes, expected",
    [
        # Nothing sent: the agent default, no base URL.
        ("claude", {}, _fields("anthropic")),
        ("codex", {}, _fields("openai")),
        ("opencode", {}, _fields("unknown")),
        ("kilo", {}, _fields("unknown")),
        ("agy", {}, _fields("google")),
        ("mcode", {}, _fields("minimax")),
        ("other", {}, _fields("unknown")),
        # tokenage.provider wins over the bare provider; an invalid one falls
        # back to the bare one, then to the default.
        (
            "opencode",
            {"tokenage.provider": "deepseek", "provider": "openai"},
            _fields("deepseek"),
        ),
        (
            "opencode",
            {"tokenage.provider": "Not Valid", "provider": "openai"},
            _fields("openai"),
        ),
        ("agy", {"provider": "x" * 65}, _fields("google")),
        ("agy", {"provider": 7}, _fields("google")),
        # custom + host: named from the host.
        (
            "claude",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "openrouter.ai"},
            _fields("openrouter", "https://openrouter.ai", "openrouter"),
        ),
        (
            "codex",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "gw.example.com"},
            _fields("gw.example.com", "https://gw.example.com", "gw.example.com"),
        ),
        # A named provider keeps its name; the host still names the base URL.
        (
            "opencode",
            {"provider": "openai", "tokenage.base_url_host": "api.openai.com"},
            _fields("openai", "https://api.openai.com", "openai"),
        ),
        # Declared names are stored as-is, built-ins included.
        ("codex", {"tokenage.provider": "ollama"}, _fields("ollama")),
        ("opencode", {"provider": "local-llama"}, _fields("local-llama")),
        (
            "codex",
            {
                "tokenage.provider": "tokenage",
                "tokenage.base_url_host": "gw.example.com",
            },
            _fields("tokenage", "https://gw.example.com", "gw.example.com"),
        ),
        # Switch off: provider only.
        ("claude", {"tokenage.provider": "custom"}, _fields("custom")),
        # Private host dropped; custom becomes local.
        (
            "claude",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "127.0.0.1"},
            _fields("local"),
        ),
        (
            "codex",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "1.1.1.1"},
            _fields("local"),
        ),
        (
            "agy",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "gw.corp.lan"},
            _fields("local"),
        ),
        (
            "claude",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "::1"},
            _fields("local"),
        ),
        (
            "opencode",
            {"provider": "openai", "tokenage.base_url_host": "localhost"},
            _fields("openai"),
        ),
        # Invalid host ignored.
        (
            "claude",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "a/b.com"},
            _fields("custom"),
        ),
        ("mcode", {"tokenage.base_url_host": "x" * 254}, _fields("minimax")),
        # Empty or malformed: dropped, provider unchanged.
        (
            "claude",
            {"tokenage.provider": "custom", "tokenage.base_url_host": ""},
            _fields("custom"),
        ),
        (
            "claude",
            {"tokenage.provider": "custom", "tokenage.base_url_host": "{env:VAR}"},
            _fields("custom"),
        ),
    ],
)
def test_provider_metadata(provider_parser_module, agent, attributes, expected):
    assert provider_parser_module.provider_metadata(agent, attributes) == expected


GATEWAY = {"tokenage.provider": "custom", "tokenage.base_url_host": "openrouter.ai"}


@pytest.mark.parametrize(
    "attributes, provider",
    [
        # Stale carrier: what Claude itself says, no host.
        (
            {"tokenage.provider": "anthropic", "anthropic.custom_base_url": True},
            "custom",
        ),
        ({**GATEWAY, "anthropic.custom_base_url": False}, None),
        ({**GATEWAY, "anthropic.custom_base_url": "false"}, None),
        ({"tokenage.provider": "local", "anthropic.custom_base_url": False}, None),
        # Agreeing, or only one side present: kept.
        ({**GATEWAY, "anthropic.custom_base_url": True}, "openrouter"),
        (
            {"tokenage.provider": "anthropic", "anthropic.custom_base_url": False},
            "anthropic",
        ),
        (GATEWAY, "openrouter"),
        ({**GATEWAY, "anthropic.custom_base_url": "maybe"}, "openrouter"),
    ],
)
def test_claude_cross_check(provider_parser_module, attributes, provider):
    fields = provider_parser_module.provider_metadata("claude", attributes)
    if provider is None:
        assert fields == _fields("anthropic")
    else:
        assert fields["provider"] == provider


@pytest.mark.parametrize(
    "attributes, provider",
    [
        # Stale header: Codex says another provider, so custom, no host.
        ({"tokenage.provider": "openai", "provider_name": "OpenRouter"}, "custom"),
        ({"tokenage.provider": "openai", "provider_name": "OpenAI"}, "openai"),
        ({**GATEWAY, "provider_name": "OpenAI"}, "openrouter"),
        ({**GATEWAY, "provider_name": "OpenRouter"}, "openrouter"),
        # A declared name is never discarded by the cross-check.
        ({"tokenage.provider": "ollama", "provider_name": "OpenAI"}, "ollama"),
        ({"tokenage.provider": "tokenage", "provider_name": "OpenAI"}, "tokenage"),
    ],
)
def test_codex_cross_check(provider_parser_module, attributes, provider):
    fields = provider_parser_module.provider_metadata("codex", attributes)
    assert fields["provider"] == provider


def test_cross_check_signals_are_per_agent(provider_parser_module):
    # Another agent's signal never marks a record stale.
    fields = provider_parser_module.provider_metadata(
        "opencode", {**GATEWAY, "anthropic.custom_base_url": False}
    )
    assert fields["provider"] == "openrouter"
