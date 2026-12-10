"""Provider and base-URL host from the client: the switch, each agent's
carrier, the service refresh and the agy/mcode hooks."""

from __future__ import annotations

import io
import json
import sys
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock

import pytest

from client import agy_hooks, mcode_hooks, service, setup
from client.agents import claude, codex, kilo, opencode
from client.provider import report_base_url

ENDPOINT = "http://localhost:4001/otlp/v1/logs"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / ".tokenage"))
    for key in (
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
        "OTEL_RESOURCE_ATTRIBUTES",
    ):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def switch(home: Path, text: str) -> None:
    path = home / ".tokenage" / "client.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def quiet(call, *args):
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return call(*args)


# ------------------------------------------------------------------ switch


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, True),
        ("agents: [claude]\n", True),
        ("report_base_url: true\n", True),
        ("report_base_url: false\n", False),
        ("agents: [codex]\nreport_base_url: False  # keep my gateway private\n", False),
        ("report_base_url: no\n", False),
        ("report_base_url: off\n", False),
        ('report_base_url: "false"\n', False),  # Quoted still means off.
        ("report_base_url: 'off'\n", False),
        ("report_base_url: 0\n", False),
        ('"report_base_url": false\n', False),  # A quoted key.
        ("proxy:\n  report_base_url: false\n", True),  # Not top-level.
        ("{report_base_url: false}\n", False),  # A flow mapping.
        ("{proxy: {report_base_url: false}}\n", True),  # Nested flow: not top-level.
        ("x: {report_base_url: false}\n", True),  # Flow value: not top-level.
        ("  report_base_url: false\n", False),  # Uniformly indented root.
        ("  agents: [claude]\n  report_base_url: false\n", False),
        ("{\n  # don't report\n  report_base_url: false\n}\n", False),  # Comment.
        ('{"note": "a\\"b", "report_base_url": false}\n', False),  # Escaped quote.
        ("report_base_url:\n  false\n", False),  # Value on the next line.
        ("report_base_url: false\nproxy: {\n  report_base_url: true\n}\n", False),
        ("--- # client config\n{report_base_url: false}\n", False),
        ("\ufeffreport_base_url: false\n", False),  # BOM.
        ("# report_base_url: false\nagents: [claude]\n", True),  # Only a comment.
        ("report_base_url: [\n", False),  # Unparsable: fail closed.
        ("- report_base_url\n", False),  # Not a mapping: fail closed.
    ],
)
def test_switch_defaults_on_and_only_a_yaml_false_turns_it_off(home, text, expected):
    if text is not None:
        switch(home, text)
    assert report_base_url() is expected


def test_switch_fails_closed_without_pyyaml(home, monkeypatch):
    switch(home, "report_base_url: true\n")
    monkeypatch.setitem(sys.modules, "yaml", None)  # import yaml raises.
    assert report_base_url() is False
    switch(home, "agents: [claude]\n")
    assert report_base_url() is True  # Never named: no import needed.


def test_switch_fails_closed_on_an_unreadable_file(home):
    switch(home, "agents: [claude]\n")
    (home / ".tokenage" / "client.yaml").write_bytes(b"\xff\x00bad")  # Not UTF-8.
    assert report_base_url() is False


# ------------------------------------------------------------------ claude


def claude_env(home: Path, env: dict, *, configure: bool = True) -> dict:
    path = home / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": env}))
    if configure:
        assert quiet(claude.configure, path, ENDPOINT, "tok") == 0
    return json.loads(path.read_text())["env"]


@pytest.mark.parametrize(
    ("url", "report", "expected"),
    [
        (None, True, "tokenage.provider=anthropic"),
        (
            "https://OpenRouter.ai/api/v1?key=secret",
            True,
            "tokenage.provider=custom,tokenage.base_url_host=openrouter.ai",
        ),
        ("https://openrouter.ai/api", False, "tokenage.provider=custom"),
        ("http://127.0.0.1:8080", True, "tokenage.provider=local"),
        ("http://gateway.corp.internal", True, "tokenage.provider=local"),
        (None, False, "tokenage.provider=anthropic"),
    ],
)
def test_claude_resolves_its_settings_base_url(home, url, report, expected):
    if not report:
        switch(home, "report_base_url: false\n")
    env = claude_env(home, {"ANTHROPIC_BASE_URL": url} if url else {})
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == expected
    assert "secret" not in json.dumps(env["OTEL_RESOURCE_ATTRIBUTES"])


def test_claude_merges_in_place_and_disable_removes_only_ours(home):
    env = claude_env(
        home,
        {
            "ANTHROPIC_BASE_URL": "https://gw.example.com",
            "OTEL_RESOURCE_ATTRIBUTES": (
                "team=a,tokenage.provider=stale,service.version=9"
            ),
        },
    )
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == (
        "team=a,tokenage.provider=custom,service.version=9,"
        "tokenage.base_url_host=gw.example.com"
    )

    path = home / ".claude" / "settings.json"
    assert quiet(claude.disable, path, ENDPOINT) == 0
    env = json.loads(path.read_text())["env"]
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "team=a,service.version=9"


def test_claude_disable_drops_the_variable_when_nothing_else_is_left(home):
    env = claude_env(home, {})
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "tokenage.provider=anthropic"
    path = home / ".claude" / "settings.json"
    assert quiet(claude.disable, path, ENDPOINT) == 0
    assert "OTEL_RESOURCE_ATTRIBUTES" not in json.loads(path.read_text()).get("env", {})


def test_claude_disable_of_another_collector_keeps_the_attributes(home):
    claude_env(home, {})
    path = home / ".claude" / "settings.json"
    quiet(claude.disable, path, "https://other.example/v1/logs")
    env = json.loads(path.read_text())["env"]
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "tokenage.provider=anthropic"


# ------------------------------------------------------------------- codex


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, ("openai", None)),
        ({"model_provider": "openai"}, ("openai", None)),
        (
            {"openai_base_url": "https://us.api.openai.com/v1"},
            ("custom", "us.api.openai.com"),
        ),
        # No declared provider: the host rule on `openai_base_url`.
        (
            {"openai_base_url": "https://openrouter.ai/api/v1"},
            ("custom", "openrouter.ai"),
        ),
        (
            {"openai_base_url": "http://localhost:11434/v1"},
            ("local", None),
        ),
        (
            {"model_provider": "  ", "openai_base_url": "https://openrouter.ai/api/v1"},
            ("custom", "openrouter.ai"),
        ),
        (
            {
                "model_provider": "openrouter",
                "model_providers": {
                    "openrouter": {"base_url": "https://openrouter.ai/api/v1"}
                },
            },
            ("openrouter", "openrouter.ai"),
        ),
        (
            {"model_provider": "gw", "model_providers": {"gw": {"name": "GW"}}},
            ("gw", None),
        ),
        # A named provider keeps its name on a private host; no host is sent.
        (
            {
                "model_provider": "lan",
                "model_providers": {"lan": {"base_url": "http://192.168.1.5:8000/v1"}},
            },
            ("lan", None),
        ),
        (
            {
                "model_provider": "tokenage",
                "model_providers": {
                    "tokenage": {"base_url": "http://10.0.0.7:11434/v1"}
                },
            },
            ("tokenage", None),
        ),
        (
            {
                "model_provider": "tsgw",
                "model_providers": {
                    "tsgw": {"base_url": "https://node.tail1234.ts.net/v1"}
                },
            },
            ("tsgw", None),
        ),
        ({"model_provider": "oss"}, ("oss", None)),
        ({"model_provider": "ollama"}, ("ollama", None)),
        ({"model_provider": "lmstudio"}, ("lmstudio", None)),
        (
            {
                "model_provider": "OpenRouter",
                "model_providers": {
                    "OpenRouter": {"base_url": "https://openrouter.ai/api/v1"}
                },
            },
            ("openrouter", "openrouter.ai"),
        ),
        # "OpenAI" is not the raw built-in id: a declared name, lowercased,
        # with the host from its own entry (not `resolve`'s custom).
        (
            {
                "model_provider": "OpenAI",
                "model_providers": {
                    "OpenAI": {"base_url": "https://openrouter.ai/api/v1"}
                },
            },
            ("openai", "openrouter.ai"),
        ),
        # A declared name that is an IP literal or ends in a private suffix
        # is local; a versioned or ordinary name is kept as-is.
        ({"model_provider": "10.0.0.7"}, ("local", None)),
        (
            {
                "model_provider": "10.0.0.7",
                "model_providers": {
                    "10.0.0.7": {"base_url": "https://openrouter.ai/api/v1"}
                },
            },
            ("local", None),
        ),
        ({"model_provider": "192.168.1.5"}, ("local", None)),
        ({"model_provider": "::1"}, ("local", None)),
        ({"model_provider": "gpu.tail1234.ts.net"}, ("local", None)),
        ({"model_provider": "box.lan"}, ("local", None)),
        ({"model_provider": "qwen2.5"}, ("qwen2.5", None)),
        ({"model_provider": "llama3.2"}, ("llama3.2", None)),
        ({"model_provider": "gpt-4.1"}, ("gpt-4.1", None)),
        ({"model_provider": "deepseek-v3.2"}, ("deepseek-v3.2", None)),
        ({"model_provider": "local-llama"}, ("local-llama", None)),
        ({"model_provider": "localhost"}, ("localhost", None)),
        (
            {
                "model_provider": "qwen2.5",
                "model_providers": {
                    "qwen2.5": {"base_url": "https://openrouter.ai/api/v1"}
                },
            },
            ("qwen2.5", "openrouter.ai"),
        ),
        (
            {
                "model_provider": "localhost",
                "model_providers": {
                    "localhost": {"base_url": "https://openrouter.ai/api/v1"}
                },
            },
            ("localhost", "openrouter.ai"),
        ),
        ({"model_provider": "Bad Name!"}, ("custom", None)),
        # Only the active provider counts, never the first base_url in the file.
        (
            {"model_providers": {"gw": {"base_url": "https://gw.example.com"}}},
            ("openai", None),
        ),
        # The selected profile's model_provider wins over the top-level one.
        (
            {
                "profile": "lan",
                "model_provider": "openai",
                "profiles": {"lan": {"model_provider": "oss"}, "x": {}},
            },
            ("oss", None),
        ),
        (
            {"profile": "x", "profiles": {"x": {"model": "o3"}}},
            ("openai", None),
        ),
    ],
)
def test_codex_resolves_the_active_model_provider(config, expected):
    assert codex.resolve_provider(config, True) == expected


def test_codex_switch_off_drops_only_the_host():
    config = {"openai_base_url": "https://gw.example.com/v1"}
    assert codex.resolve_provider(config, False) == ("custom", None)
    assert codex.resolve_provider(config, True) == ("custom", "gw.example.com")
    or_config = {"openai_base_url": "https://openrouter.ai/api/v1"}
    assert codex.resolve_provider(or_config, False) == ("custom", None)
    assert codex.resolve_provider(or_config, True) == ("custom", "openrouter.ai")
    assert codex.resolve_provider({}, False) == ("openai", None)
    assert codex.resolve_provider({}, True) == ("openai", None)
    named = {
        "model_provider": "gw",
        "model_providers": {"gw": {"base_url": "https://gw.example.com"}},
    }
    assert codex.resolve_provider(named, False) == ("gw", None)
    assert codex.resolve_provider(named, True) == ("gw", "gw.example.com")


def codex_config(home: Path, text: str) -> Path:
    path = home / ".codex" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def codex_headers(path: Path) -> dict:
    return tomllib.loads(path.read_text())["otel"]["exporter"]["otlp-http"]["headers"]


def test_codex_writes_headers_next_to_the_token_and_disable_removes_them(home):
    path = codex_config(
        home,
        'model_provider = "or"\n'
        '[model_providers.or]\nbase_url = "https://openrouter.ai/api/v1"\n',
    )
    assert quiet(codex.configure, path, ENDPOINT, "tok") == 0
    assert codex_headers(path) == {
        "x-tokenage-token": "tok",
        "x-tokenage-provider": "or",
        "x-tokenage-base-url-host": "openrouter.ai",
    }

    switch(home, "report_base_url: false\n")
    assert quiet(codex.configure, path, ENDPOINT, "tok") == 0
    assert codex_headers(path) == {
        "x-tokenage-token": "tok",
        "x-tokenage-provider": "or",
    }

    assert quiet(codex.disable, path, ENDPOINT) == 0
    assert "x-tokenage" not in path.read_text()


# ----------------------------------------------------------------- plugins


def built_plugin_root(home: Path, name: str) -> Path:
    dist = home / "repo" / "plugins" / name / "dist"
    dist.mkdir(parents=True)
    (dist / "index.js").write_text("export default async () => ({})\n")
    return home / "repo"


@pytest.mark.parametrize("module", [opencode, kilo])
def test_plugin_option_is_written_only_while_the_switch_is_off(home, module):
    root = built_plugin_root(home, module.NAME)
    assert quiet(module.configure, root, ENDPOINT, "tok") == 0
    (entry,) = json.loads(module.config_path().read_text())["plugin"]
    assert entry[1] == {"endpoint": ENDPOINT, "token": "tok"}

    switch(home, "report_base_url: false\n")
    assert quiet(module.configure, root, ENDPOINT, "tok") == 0
    (entry,) = json.loads(module.config_path().read_text())["plugin"]
    assert entry[1] == {"endpoint": ENDPOINT, "token": "tok", "reportBaseUrl": False}


# ----------------------------------------------------------------- service


@pytest.fixture
def wired(home, monkeypatch):
    """Claude, Codex and OpenCode wired to our collector, the switch on."""
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        service, "agents_to_track", lambda: ["claude", "codex", "opencode"]
    )
    credentials = home / ".tokenage" / "credentials.json"
    credentials.parent.mkdir(parents=True, exist_ok=True)
    credentials.write_text(json.dumps({"otlp_logs_endpoint": ENDPOINT}))
    claude_env(home, {"ANTHROPIC_BASE_URL": "https://gw.example.com"})
    codex_path = codex_config(home, 'openai_base_url = "https://gw.example.com"\n')
    assert quiet(codex.configure, codex_path, ENDPOINT, "tok") == 0
    root = built_plugin_root(home, "opencode")
    assert quiet(opencode.configure, root, ENDPOINT, "tok") == 0
    return {
        "claude": home / ".claude" / "settings.json",
        "codex": codex_path,
        "opencode": opencode.config_path(),
    }


def snapshot(paths: dict) -> dict:
    return {name: (p.read_bytes(), p.stat().st_mtime_ns) for name, p in paths.items()}


def check() -> None:
    service._check_once({"last_report_at": None, "last_report_status": None})


def test_refresh_leaves_unchanged_files_byte_identical(wired):
    before = snapshot(wired)
    check()
    assert snapshot(wired) == before


def test_refresh_rewrites_when_the_switch_flips_and_back(home, wired):
    switch(home, "report_base_url: false\n")
    check()
    env = json.loads(wired["claude"].read_text())["env"]
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "tokenage.provider=custom"
    assert codex_headers(wired["codex"]) == {
        "x-tokenage-token": "tok",
        "x-tokenage-provider": "custom",
    }
    (entry,) = json.loads(wired["opencode"].read_text())["plugin"]
    assert entry[1]["reportBaseUrl"] is False

    after_off = snapshot(wired)
    check()
    assert snapshot(wired) == after_off

    switch(home, "report_base_url: true\n")
    check()
    env = json.loads(wired["claude"].read_text())["env"]
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == (
        "tokenage.provider=custom,tokenage.base_url_host=gw.example.com"
    )
    assert codex_headers(wired["codex"])["x-tokenage-base-url-host"] == (
        "gw.example.com"
    )
    (entry,) = json.loads(wired["opencode"].read_text())["plugin"]
    assert "reportBaseUrl" not in entry[1]


def test_refresh_follows_a_changed_base_url(wired):
    settings = json.loads(wired["claude"].read_text())
    settings["env"]["ANTHROPIC_BASE_URL"] = "http://localhost:4000"
    wired["claude"].write_text(json.dumps(settings))
    wired["codex"].write_text(
        wired["codex"]
        .read_text()
        .replace('openai_base_url = "https://gw.example.com"\n', "")
    )
    check()
    env = json.loads(wired["claude"].read_text())["env"]
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "tokenage.provider=local"
    assert codex_headers(wired["codex"]) == {
        "x-tokenage-token": "tok",
        "x-tokenage-provider": "openai",
    }


def test_refresh_skips_untracked_and_foreign_agents(home, wired, monkeypatch):
    monkeypatch.setattr(service, "agents_to_track", lambda: ["codex"])
    foreign = wired["codex"].read_text().replace(ENDPOINT, "https://other.example")
    wired["codex"].write_text(foreign)
    switch(home, "report_base_url: false\n")
    before = snapshot(wired)
    check()
    assert snapshot(wired) == before  # Claude untracked, Codex not ours.


def test_refresh_never_raises(home, wired, monkeypatch):
    def broken(*args):
        raise ValueError("cannot read Claude configuration")

    monkeypatch.setattr(claude, "refresh_provider", broken)
    monkeypatch.setattr(service, "agents_to_track", broken)
    check()  # Nothing to track: the check itself still runs.

    monkeypatch.setattr(
        service, "agents_to_track", lambda: ["claude", "codex", "opencode"]
    )
    switch(home, "report_base_url: false\n")
    check()  # Claude fails; the other agents still refresh.
    assert "x-tokenage-base-url-host" not in codex_headers(wired["codex"])


def test_refresh_never_builds_a_plugin(home, wired, monkeypatch):
    no_npm = Mock()
    monkeypatch.setattr("client.agents.plugin.run_npm", no_npm)
    switch(home, "report_base_url: false\n")
    check()
    no_npm.assert_not_called()


# --------------------------------------------------------------------- agy


def attributes(records: list[dict]) -> dict:
    return {a["key"]: a["value"]["stringValue"] for a in records}


@pytest.mark.parametrize(
    ("env", "report", "expected"),
    [
        ({}, True, {"provider": "google"}),
        ({}, False, {"provider": "google"}),
        (
            {"GOOGLE_GEMINI_BASE_URL": "https://gemini.gw.example.com/v1"},
            True,
            {"provider": "custom", "tokenage.base_url_host": "gemini.gw.example.com"},
        ),
        (
            {"GOOGLE_VERTEX_BASE_URL": "https://vertex.gw.example.com"},
            True,
            {"provider": "custom", "tokenage.base_url_host": "vertex.gw.example.com"},
        ),
        (
            {
                "GOOGLE_GEMINI_BASE_URL": "https://first.example.com",
                "GOOGLE_VERTEX_BASE_URL": "https://second.example.com",
            },
            True,
            {"provider": "custom", "tokenage.base_url_host": "first.example.com"},
        ),
        (
            {"GOOGLE_GEMINI_BASE_URL": "https://gemini.gw.example.com"},
            False,
            {"provider": "custom"},
        ),
        (
            {"GOOGLE_GEMINI_BASE_URL": "http://localhost:9000"},
            True,
            {"provider": "local"},
        ),
    ],
)
def test_agy_reads_the_base_url_from_its_own_env(
    home, monkeypatch, env, report, expected
):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    if not report:
        switch(home, "report_base_url: false\n")
    assert attributes(agy_hooks._provider_attributes()) == expected


# ------------------------------------------------------------------- mcode

# The shape mcode 0.7.4 writes (key redacted), plus custom providers in each
# accepted spelling and noise the parser must step over.
CONFIG = """\
defaultModel: minimax/MiniMax-M4
# a comment
provider:
  minimax:
    name: MiniMax
    npm: "@ai-sdk/anthropic"
    models:
      MiniMax-M4:
        name: MiniMax-M4
    options:
      apiKey: not-a-real-key
      baseURL: https://agent.minimaxi.com/mavis/api/v1/llm/v1
  openrouter:
    options:
      baseURL: "https://openrouter.ai/api/v1"  # quoted, commented
custom_provider:
  corp:
    baseUrl: https://llm.corp.example.com/v1
    notes: |
      baseURL: https://not-this.example.com
  lan:
    baseURL: http://10.0.0.7:8000/v1
  nested:
    options:
      baseURL: 'https://nested.example.com'
  bare:
    name: no url here
"""


def test_mcode_config_parser_reads_only_base_urls():
    urls = mcode_hooks.base_urls(CONFIG)
    assert urls == {
        ("provider", "minimax"): "https://agent.minimaxi.com/mavis/api/v1/llm/v1",
        ("provider", "openrouter"): "https://openrouter.ai/api/v1",
        ("custom_provider", "corp"): "https://llm.corp.example.com/v1",
        ("custom_provider", "lan"): "http://10.0.0.7:8000/v1",
        ("custom_provider", "nested"): "https://nested.example.com",
    }
    assert "not-a-real-key" not in repr(urls)


def endpoints(data_dir: Path, config: str | None, region: str | None = None):
    data_dir.mkdir(parents=True, exist_ok=True)
    if config is not None:
        (data_dir / "config.yaml").write_text(config)
    if region is not None:
        prefs = data_dir / "preferences"
        prefs.mkdir()
        (prefs / "mcode-region.json").write_text(
            json.dumps({"version": 1, "regions": {"prod": region}})
        )
    return mcode_hooks._endpoints(data_dir)


@pytest.mark.parametrize(
    ("prefix", "provider", "expected"),
    [
        ("minimax", "minimax", ("minimax", "agent.minimaxi.com")),
        # An overridden public id is custom; the server names it from the host.
        ("openrouter", "openrouter", ("custom", "openrouter.ai")),
        ("custom_provider:corp", "custom", ("custom", "llm.corp.example.com")),
        ("custom_provider:nested", "custom", ("custom", "nested.example.com")),
        ("custom_provider:lan", "custom", ("local", None)),
        ("custom_provider:bare", "custom", ("custom", None)),
        ("deepseek", "deepseek", ("deepseek", None)),  # No override.
    ],
)
def test_mcode_rows_take_their_providers_host(tmp_path, prefix, provider, expected):
    found = endpoints(tmp_path / "profile", CONFIG)
    assert mcode_hooks._row_endpoint(prefix, provider, found) == expected


def test_mcode_private_minimax_suffix_is_local(tmp_path):
    # A private name under a MiniMax suffix is local, never the managed host.
    config = (
        "provider:\n  minimax:\n    options:\n"
        "      baseURL: https://10.0.0.7.minimax.io/v1\n"
    )
    found = endpoints(tmp_path / "profile", config)
    assert mcode_hooks._row_endpoint("minimax", "minimax", found) == ("local", None)


def test_mcode_overridden_managed_provider_is_custom(tmp_path):
    config = "provider:\n  minimax:\n    options:\n      baseURL: https://openrouter.ai/api\n"
    found = endpoints(tmp_path / "profile", config)
    assert mcode_hooks._row_endpoint("minimax", "minimax", found) == (
        "custom",
        "openrouter.ai",
    )
    switch(tmp_path, "report_base_url: false\n")
    found = endpoints(tmp_path / "other", CONFIG)
    assert mcode_hooks._row_endpoint("openrouter", "openrouter", found) == (
        "custom",
        None,
    )


@pytest.mark.parametrize(
    ("region", "host"),
    [
        (None, "agent.minimax.io"),
        ("global", "agent.minimax.io"),
        ("cn", "agent.minimax.cn"),
    ],
)
def test_mcode_managed_default_follows_the_region(tmp_path, region, host):
    found = endpoints(tmp_path / "profile", None, region)
    assert mcode_hooks._row_endpoint("minimax", "minimax", found) == ("minimax", host)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (None, ("minimax", None)),
        ("https://agent.minimax.io/mavis", ("minimax", None)),
        ("https://api.minimaxi.com/anthropic", ("minimax", None)),
        ("https://llm.corp.example.com", ("custom", None)),
        ("http://127.0.0.1:9000", ("local", None)),
    ],
)
def test_mcode_switch_off_sends_no_host(tmp_path, url, expected):
    switch(tmp_path, "report_base_url: false\n")
    config = (
        f"provider:\n  minimax:\n    options:\n      baseURL: {url}\n" if url else None
    )
    found = endpoints(tmp_path / "profile", config)
    assert mcode_hooks._row_endpoint("minimax", "minimax", found) == expected
    found = endpoints(tmp_path / "other", CONFIG)
    assert mcode_hooks._row_endpoint("custom_provider:corp", "custom", found) == (
        "custom",
        None,
    )


def test_mcode_hook_sends_the_host_on_each_row(tmp_path, monkeypatch, capsys):
    """End to end through the hook: the config is read from the data dir."""
    from tests.client.test_mcode import add_row, hook, ledger, sign_in

    sign_in("fake-ingest")
    data_dir = tmp_path / "profile"
    db = ledger(data_dir)
    (data_dir / "config.yaml").write_text(CONFIG)
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(data_dir))
    hook("session-start", monkeypatch, capsys)
    add_row(db, model="custom_provider:corp/gpt-5")
    add_row(db, model="custom_provider:lan/qwen")
    hook("stop", monkeypatch, capsys)

    spool = tmp_path / ".tokenage" / "spool" / "otlp"
    records = [
        attributes([a for a in r["attributes"] if "stringValue" in a["value"]])
        for path in sorted(spool.glob("*.json"))
        for r in json.loads(path.read_text())["resourceLogs"][0]["scopeLogs"][0][
            "logRecords"
        ]
    ]
    assert [(r["provider"], r.get("tokenage.base_url_host")) for r in records] == [
        ("custom", "llm.corp.example.com"),
        ("local", None),
    ]


def test_codex_ignores_a_non_string_profile():
    config = {"profile": ["x"], "profiles": {"x": {"model_provider": "oss"}}}
    assert codex.resolve_provider(config, True) == ("openai", None)


def test_claude_setup_keeps_the_shells_resource_attributes(home, monkeypatch):
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "team=infra")
    path = home / ".claude" / "settings.json"
    quiet(claude.configure, path, ENDPOINT)
    env = json.loads(path.read_text())["env"]
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "team=infra,tokenage.provider=anthropic"


def test_config_writes_are_atomic_and_keep_a_symlink(home):
    from client.agents import write_private

    real = home / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}")
    link = home / "settings.json"
    link.symlink_to(real)
    write_private(link, '{"a": 1}\n')
    assert link.is_symlink() and real.read_text() == '{"a": 1}\n'
    assert real.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in real.parent.iterdir()] == ["settings.json"]


@pytest.mark.parametrize(
    ("base_url", "switch_text", "expected"),
    [
        ("https://gw.example.com/v1?k=x", "", ("Corp", "https://gw.example.com")),
        ("http://192.168.1.5:11434/v1", "", ("local", None)),
        (
            "https://gw.example.com/v1",
            "report_base_url: false\n",
            ("custom", None),
        ),
    ],
)
def test_proxy_reports_follow_the_same_rules(home, base_url, switch_text, expected):
    from client.proxy.report import build_report

    switch(home, switch_text)
    report = build_report(
        provider="Corp",
        model="m",
        endpoint="/v1/chat/completions",
        base_url=base_url,
        client_source=None,
        raw_usage={},
        tool_calls=[],
        prompt_length=0,
        latency_ms=1,
        ttft_ms=None,
        status=200,
    )
    assert (report.provider, report.base_url) == expected
