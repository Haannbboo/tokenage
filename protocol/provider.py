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
# A last label a resolver reads as a number (WHATWG "ends in a number"):
# 127.1, 0177.0.0.1, 0x7f.0.0.0x1. ASCII only, as in TypeScript.
_NUMERIC_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")
# Four dot-separated decimal octets anywhere in the name: an IP literal, or a
# wildcard-DNS name that embeds one (10.0.0.5.nip.io).
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"
_EMBEDDED_IPV4 = re.compile(rf"(?<![^.]){_OCTET}(?:\.{_OCTET}){{3}}(?![^.])")


def valid_provider(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _PROVIDER.fullmatch(value) is not None


def valid_host(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _HOST.fullmatch(value) is not None


def base_url_host(url: object) -> str | None:
    """The URL's host: lowercase, no scheme, port, path, query or credentials.

    None when there is no usable host. An IPv6 literal comes back bare
    (``::1``); like every IP literal it is private, so it is never sent.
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
    """Any IP literal (a raw address is no provider name and can identify the
    user's own machine or network), a name that embeds an IPv4 address
    (``10.0.0.5.nip.io``), localhost, a single-label name, a numeric last
    label (``127.1``, ``0x7f.0.0.0x1``: resolvers read them as addresses), or
    a local-only DNS suffix."""
    host = host.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return (
            host == "localhost"
            or "." not in host
            or _NUMERIC_LABEL.fullmatch(host.rpartition(".")[2]) is not None
            or _EMBEDDED_IPV4.search(host) is not None
            or host.endswith(_PRIVATE_SUFFIXES)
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
