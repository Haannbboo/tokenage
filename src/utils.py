import re

_MODEL_NAME_ALIASES = {
    "space-bunny-free": "stealth/space-bunny-alpha",
    "ling-3.1-flash-free": "inclusionai/ling-3.1-flash",
}


def normalize_model_name(model_name: str) -> str:
    """Normalize casing/whitespace and resolve confirmed model aliases.

    Unknown names keep provider prefixes/versions; "__variant" suffixes are stripped.
    """
    name = model_name.strip().lower()
    stripped = name.split("__", 1)[0] or name
    return _MODEL_NAME_ALIASES.get(stripped, stripped)


def normalize_provider_name(provider_name: str) -> str:
    """Fold provider casing so names share one identity.

    MiniMax is one provider however it is spelled: "MiniMax", "minimaxi",
    "minimax-cn-coding-plan", or a host such as "api.minimaxi.com".
    """
    name = provider_name.strip().lower()
    if name.startswith("minimax-") or {"minimax", "minimaxi"} & set(name.split(".")):
        return "minimax"
    return name


def normalize_tool_name(tool_name: str) -> str:
    """Fold tool name casing so e.g. `Bash`/`bash` aggregate as one tool."""
    return tool_name.lower()


def scoped_id(identifier: str, user_id: str) -> str:
    """Namespace an identifier by user.

    A provider's tool call id is only unique inside one user's traffic, and the
    proxy and the OTLP collector both report the same call: scoping makes the two
    paths store one row instead of two, and stops one user pre-empting another's.
    """
    return f"{user_id}:{identifier}"


def replace_contents(target: dict, source: dict) -> None:
    """Update target in place to match source without a clear-then-fill window."""
    target.update(source)
    for stale in set(target) - set(source):
        del target[stale]


def secs_to_micros(secs: int | float) -> int:
    """Convert epoch seconds to integer microseconds."""
    return round(secs * 1_000_000)


def micros_to_secs(micros: int) -> float:
    """Convert integer microseconds to epoch seconds."""
    return micros / 1_000_000


def client_version(value: object) -> str | None:
    """Return the value if it is a plain MAJOR.MINOR.PATCH version, else None."""
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value)
        else None
    )


def client_commit(value: object) -> str | None:
    """Return the value lowercased if it is a 40-character commit sha, else None."""
    if not isinstance(value, str):
        return None
    value = value.lower()
    return value if re.fullmatch(r"[0-9a-f]{40}", value) else None
