"""Provider and base-URL host as the client reports them.

Standard library only: agent hooks import this on every cold start. The
private-host rule is mirrored in ``plugins/shared/src/provider.ts``; keep the
two in step.
"""

from __future__ import annotations

import ipaddress
import re
from typing import TypeGuard
from urllib.parse import urlsplit

# Wire field names. Hook- and plugin-built records also carry the provider as
# the bare ``provider`` attribute, which the server reads as a fallback.
PROVIDER_ATTRIBUTE = "tokenage.provider"
HOST_ATTRIBUTE = "tokenage.base_url_host"
PROVIDER_HEADER = "x-tokenage-provider"
HOST_HEADER = "x-tokenage-base-url-host"

CUSTOM = "custom"
LOCAL = "local"

_PROVIDER = re.compile(r"[a-z0-9._-]{1,64}")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*")
_PRIVATE_SUFFIXES = (
    ".local",
    ".internal",
    ".lan",
    ".ts.net",
    ".localhost",
    ".localdomain",
    ".home.arpa",
    ".corp",
    ".intranet",
    ".private",
)
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def valid_provider(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _PROVIDER.fullmatch(value) is not None


def valid_host(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _HOST.fullmatch(value) is not None


def base_url_host(url: object) -> str | None:
    """The URL's host: lowercase, no scheme, port, path, query or credentials.

    None when there is no usable host. An IPv6 literal comes back bare
    (``::1``); it never passes ``valid_host``, so it is never sent.
    """
    if not isinstance(url, str) or not url.strip():
        return None
    text = url.strip()
    try:
        host = urlsplit(text if "://" in text else f"//{text}").hostname
    except ValueError:
        return None
    host = (host or "").rstrip(".").lower()
    # An unexpanded template such as OpenCode's "{env:VAR}" names no host.
    return host if host and "{" not in host and "}" not in host else None


def is_private_host(host: str) -> bool:
    """Loopback, private, CGNAT/tailnet, link-local, ULA, unspecified, a
    single-label name, a numeric name that is not a canonical IP (``127.1``,
    ``0177.0.0.1``: resolvers read them as addresses), or a local-only DNS
    suffix."""
    host = host.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return (
            host == "localhost"
            or "." not in host
            or host.rpartition(".")[2].isdigit()
            or host.endswith(_PRIVATE_SUFFIXES)
        )
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_unspecified
        or (isinstance(address, ipaddress.IPv4Address) and address in _CGNAT)
    )


def resolve(
    default_provider: str, base_url: str | None, report_base_url: bool
) -> tuple[str, str | None]:
    """(provider, host to send) for an agent whose endpoint may be overridden.

    No override: the agent's default provider, no host. A private host:
    ``local``, never the host. Otherwise ``custom``, with the host only while
    ``report_base_url`` is on; the server names the provider from the host.
    """
    if not base_url:
        return default_provider, None
    host = base_url_host(base_url)
    if host is not None and is_private_host(host):
        return LOCAL, None
    if host is None or not valid_host(host) or not report_base_url:
        return CUSTOM, None
    return CUSTOM, host
