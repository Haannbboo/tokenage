"""Client release numbers shared by the CLI, service and server."""

import re

VERSION_PATTERN = r"^[0-9]+\.[0-9]+\.[0-9]+$"
MAX_VERSION_LENGTH = 32


def client_version(value: object) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= MAX_VERSION_LENGTH
        and re.fullmatch(VERSION_PATTERN, value)
    ):
        return value
    return None


def version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))
