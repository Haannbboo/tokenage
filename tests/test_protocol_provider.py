import pytest

from protocol.provider import base_url_host, is_private_host, resolve, valid_host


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
    ],
)
def test_private_hosts(host):
    assert is_private_host(host)


@pytest.mark.parametrize(
    "host", ["openrouter.ai", "api.anthropic.com", "8.8.8.8", "gw.example.com"]
)
def test_public_hosts(host):
    assert not is_private_host(host)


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
    assert resolve("openai", "https://[2606:4700::1111]/v1", True) == ("custom", None)
    # An unexpanded template (OpenCode's "{env:VAR}") names no host.
    assert resolve("openai", "{env:OPENROUTER_URL}", True) == ("custom", None)


def test_valid_host():
    assert valid_host("openrouter.ai")
    assert not valid_host("-bad.example")
    assert not valid_host("a" * 254)
    assert not valid_host("Upper.example")
