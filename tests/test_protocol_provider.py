import pytest

from protocol.provider import (
    base_url_host,
    is_private_host,
    reported_private_host,
    resolve,
    valid_host,
)


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://user:pw@OpenRouter.ai:8443/api/v1?key=x", "openrouter.ai"),
        ("openrouter.ai/api", "openrouter.ai"),
        ("http://[::1]:8080/v1", "::1"),
        ("https://gw.example.com./v1", "gw.example.com"),
        ("", None),
        (None, None),
        ("https://", None),
        # Only a port may follow a bracketed IPv6 literal.
        ("https://[2606:4700:4700::1111]./v1", None),
        ("https://[::1]x/v1", None),
    ],
)
def test_base_url_host_keeps_only_the_host(url, host):
    assert base_url_host(url) == host


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "127.0.0.1",
        "127.9.9.9",
        "::1",
        "10.1.2.3",
        "172.20.0.1",
        "192.168.1.10",
        "100.100.1.1",
        "169.254.1.1",
        "fe80::1",
        "fd12::1",
        "0.0.0.0",
        "::ffff:10.0.0.1",
        "printer.local",
        "gw.corp.internal",
        "box.lan",
        "node.tail1234.ts.net",
        "app.localhost",
        "llm-gateway",
        "llm.corp",
        "gateway.home.arpa",
        "api.intranet",
        "foo.private",
        "host.localdomain",
        "127.1",
        "0177.0.0.1",
        # Every IP literal, public ones included.
        "8.8.8.8",
        "1.1.1.1",
        "2606:4700:4700::1111",
        "::ffff:8.8.8.8",
        # A hex or mixed last label is a number to resolvers.
        "0x7f.0.0.0x1",
        "10.0.0.0x5",
        "0x08.0x08.0x08.0x08",
        "0X7F.0.0.0X1",
        # A name that embeds an IPv4 address (wildcard DNS).
        "10.0.0.5.nip.io",
        "app.192.168.1.10.sslip.io",
        "192-168-1-10.sslip.io",
        "10-0-0-5.nip.io",
        "1-2-3-4.sslip.io",
        # Dashed anywhere in a label, between dashes or label edges.
        "app-192-168-1-10.sslip.io",
        "magic-10-0-0-5.nip.io",
        "app-10-0-0-5-x.example.com",
        # Wildcard-IP and loopback DNS services, any encoding.
        "--1.sslip.io",
        "fe80--1.sslip.io",
        "c0a80001.nip.io",
        "a.xip.io",
        "app.traefik.me",
        "app.localtest.me",
        "localtest.me",
        "lvh.me",
    ],
)
def test_private_hosts(host):
    assert is_private_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "openrouter.ai",
        "api.anthropic.com",
        "gw.example.com",
        # ASCII digits only, as in TypeScript.
        "foo.\u0661",
        # Not four decimal octets in a row.
        "1.2.3.example.com",
        "1.2.3.256.example.com",
        "1.2.3.4a.example.com",
        # Ordinary dashed names are not embedded addresses.
        "api-2.example.com",
        "gw-1.example.com",
        "a1-2-3-4.example.com",
        "1234-5-6-7.example.com",
        "nip.io.example.com",
    ],
)
def test_public_hosts(host):
    assert not is_private_host(host)


@pytest.mark.parametrize("host", ["", ".", "  ", " . "])
def test_empty_host_is_not_private(host):
    assert not is_private_host(host)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10.0.0.5", True),
        ("::1", True),
        ("fe80::1%eth0", True),
        ("llm-gateway", True),
        ("gw.corp.internal", True),
        ("openrouter.ai", False),
        # Not a valid host or IP literal: not classified.
        ("", False),
        ("{env:VAR}", False),
        ("-bad", False),
        ("my_gw", False),
        ("a b", False),
        (None, False),
        (5, False),
    ],
)
def test_reported_private_host(value, expected):
    assert reported_private_host(value) is expected


def test_resolve_rules():
    assert resolve("anthropic", None, True) == ("anthropic", None)
    assert resolve("anthropic", "", False) == ("anthropic", None)
    assert resolve("anthropic", "https://openrouter.ai/api", True) == (
        "custom",
        "openrouter.ai",
    )
    assert resolve("anthropic", "https://openrouter.ai/api", False) == ("custom", None)
    assert resolve("openai", "http://127.0.0.1:4000/v1", True) == ("local", None)
    assert resolve("openai", "http://127.0.0.1:4000/v1", False) == ("local", None)
    # Unusable or non-ASCII hosts are never sent.
    assert resolve("openai", "https://ü.example/v1", True) == ("custom", None)
    # Any IP literal is local, public ones included.
    assert resolve("openai", "https://[2606:4700::1111]/v1", True) == ("local", None)
    assert resolve("openai", "https://[::ffff:8.8.8.8]/v1", True) == ("local", None)
    assert resolve("openai", "https://8.8.8.8/v1", True) == ("local", None)
    assert resolve("openai", "http://0x7f.0.0.0x1:11434/v1", True) == ("local", None)
    assert resolve("openai", "https://10.0.0.5.nip.io/v1", True) == ("local", None)
    assert resolve("openai", "https://192-168-1-10.sslip.io/v1", True) == (
        "local",
        None,
    )
    # An unexpanded template (OpenCode's "{env:VAR}") names no host.
    assert resolve("openai", "{env:OPENROUTER_URL}", True) == ("custom", None)


def test_valid_host():
    assert valid_host("openrouter.ai")
    assert not valid_host("-bad.example")
    assert not valid_host("a" * 254)
    assert not valid_host("Upper.example")
