"""Provider and base URL for a usage row, from what the client reported.

The server never reads its own agent config files: they describe the
operator's machine, not the user's. Only the host -> display-name mapping
lives here, so it can change with server releases.
"""

from collections.abc import Mapping

from protocol.provider import (
    CUSTOM,
    HOST_ATTRIBUTE,
    LOCAL,
    PROVIDER_ATTRIBUTE,
    reported_private_host,
    valid_host,
    valid_provider,
)

from .utils import normalize_provider_name

# Host domain -> display name, matched on whole labels and checked in order.
# Unknown hosts show as-is (MiniMax hosts fold to "minimax" either way).
PROVIDER_RULES: list[tuple[str, str]] = [
    ("xiaomimimo.com", "Xiaomi"),
    ("anthropic.com", "Anthropic"),
    ("openrouter.ai", "OpenRouter"),
    ("openai.com", "OpenAI"),
    ("github.com", "GitHub"),
    ("githubcopilot.com", "GitHub"),
    ("stepfun.com", "StepFun"),
    ("azure.com", "Azure"),
    ("googleapis.com", "Google"),
    ("google.com", "Google"),
    ("amazonaws.com", "AWS"),
]

AGENT_DEFAULTS: dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai",
    "opencode": "unknown",
    "kilo": "unknown",
    "agy": "google",
    "mcode": "minimax",
}

# Agent-native signals that tell whether the client's carrier is stale.
CLAUDE_CUSTOM_BASE_URL = "anthropic.custom_base_url"
CODEX_PROVIDER_NAME = "provider_name"


def host_name(host: str) -> str:
    """Display name for a base-URL host; an unknown host is its own name."""
    for domain, name in PROVIDER_RULES:
        if host == domain or host.endswith(f".{domain}"):
            return normalize_provider_name(name)
    return normalize_provider_name(host)


def _stale(agent: str, sent: str, attributes: Mapping[str, object]) -> str | None:
    """The provider to store, without a host, when the agent's own signal
    says the client's carrier is stale (e.g. a base URL set only in a shell);
    None when it agrees or says nothing."""
    if agent == "claude":
        custom = {"true": True, "false": False}.get(
            str(attributes.get(CLAUDE_CUSTOM_BASE_URL)).lower()
        )
        if custom is True and sent == "anthropic":
            return CUSTOM
        if custom is False and sent in (CUSTOM, LOCAL):
            return "anthropic"
    elif agent == "codex":
        # A non-openai header is a declared provider name, kept as-is;
        # `openai` is sent only for the undeclared default, so it here
        # with another provider_name is a stale header.
        name = attributes.get(CODEX_PROVIDER_NAME)
        if sent == "openai" and isinstance(name, str) and name.lower() != "openai":
            return CUSTOM
    return None


def provider_metadata(agent: str, attributes: Mapping[str, object]) -> dict:
    """provider, base_url, base_url_provider and base_url_source for a row.

    *attributes* are the record's values by key: ``tokenage.provider`` (else
    the bare ``provider``), ``tokenage.base_url_host`` and the agent's
    cross-check signal. All are untrusted: an invalid value is ignored.
    """
    provider = next(
        (
            value
            for value in (
                attributes.get(PROVIDER_ATTRIBUTE),
                attributes.get("provider"),
            )
            if valid_provider(value)
        ),
        None,
    )
    host = attributes.get(HOST_ATTRIBUTE)
    if reported_private_host(host):
        # Defence in depth for direct callers: the client never sends one, and
        # ingest drops it before the queue and stores `custom` as `local` too.
        host = None
        if provider == CUSTOM:
            provider = LOCAL
    elif not valid_host(host):
        host = None
    if provider is not None and (fixed := _stale(agent, provider, attributes)):
        provider, host = fixed, None
    provider = provider or AGENT_DEFAULTS.get(agent, "unknown")
    if host is None:
        return {
            "provider": normalize_provider_name(provider),
            "base_url": None,
            "base_url_provider": None,
            "base_url_source": None,
        }
    name = host_name(host)
    return {
        "provider": name if provider == CUSTOM else normalize_provider_name(provider),
        "base_url": f"https://{host}",
        "base_url_provider": name,
        "base_url_source": "client",
    }
