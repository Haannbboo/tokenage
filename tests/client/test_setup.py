"""``tokenage setup`` — the client owns agent configuration.

These tests run the real ``client.agents`` modules, so they cover the whole path:
the client decides the endpoint and the modules write only their own keys. The
server deliberately does not do this any more.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import httpx
import pytest

from client import auth, paths, setup

ENDPOINT = "https://app.example.com/otlp/v1/logs"


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOKENAGE_HOME", str(home / ".tokenage"))
    monkeypatch.delenv("TOKENAGE_ROOT", raising=False)
    monkeypatch.delenv("TOKENAGE_CONFIG", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", raising=False)
    monkeypatch.setattr(
        setup.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"codex", "claude"} else None,
    )
    # An installed agent has its config directory. the codex module
    # deliberately refuses to create it.
    (home / ".codex").mkdir()
    (home / ".claude").mkdir()
    # Logout revocation is covered in test_client_auth; keep these offline.
    monkeypatch.setattr(auth, "_revoke_logout_device", lambda credentials: False)
    monkeypatch.setattr("client.service._manager", lambda: None)
    for key in (
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture
def trae_config(machine, monkeypatch):
    which = setup.shutil.which
    monkeypatch.setattr(
        setup.shutil,
        "which",
        lambda name: "/bin/trae" if name == "trae" else which(name),
    )
    target = machine / ".trae" / "traecli.toml"
    target.parent.mkdir()
    target.touch()
    return target


@pytest.mark.parametrize("command", ["traex", "trae-cli", "traecli"])
def test_traex_command_detection(machine, monkeypatch, command):
    monkeypatch.setattr(
        setup.shutil, "which", lambda name: "/bin/" + name if name == command else None
    )
    assert setup.installed_agents() == ["traex"]
    assert setup.agent_path("traex") == "/bin/" + command


def test_trae_ide_alone_is_ignored(machine, monkeypatch):
    from client import status

    (machine / ".trae").mkdir()
    monkeypatch.setattr(
        setup.shutil, "which", lambda name: "/bin/trae" if name == "trae" else None
    )
    _sign_in(machine)
    assert setup.installed_agents() == setup.agents_to_track() == []
    assert setup.run_setup(disable=False) == 0
    assert not (machine / ".trae" / "traecli.toml").exists()
    assert not status.collect()["detected"]["traex"]["found"]


def test_traex_config_alone_is_ignored(trae_config, monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup.agent_path("traex") is None


def test_traex_config_detection_and_wiring(trae_config, monkeypatch, capsys):
    from client import hooks

    assert setup.agent_targets()["traex"] == str(trae_config)
    assert setup.agent_path("traex") == "/bin/trae"
    monkeypatch.setattr(setup, "_available_relay", lambda **kw: None)
    assert setup.wire_agents(
        logs_endpoint=ENDPOINT, token="secret", agents=["traex"]
    ) == ["traex"]
    assert "Trae CLI: open /hooks and review/trust" in capsys.readouterr().out

    config = tomllib.loads(trae_config.read_text())
    assert config["otel"]["exporter"]["otlp-http"]["headers"] == {
        "x-tokenage-source": "traex",
        "x-tokenage-provider": "traex",
        "x-tokenage-token": "secret",
    }
    hook = config["hooks"]["SessionStart"][0]["hooks"][0]
    assert hook["command"] == hooks.hook_command("traex")


def _record_relay():
    auth.save_private_object(
        paths.relay_state_path(), {"port": paths.DEFAULT_RELAY_PORT}
    )


def _sign_in(home: Path, endpoint: str = ENDPOINT) -> None:
    path = home / ".tokenage" / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "server_url": "https://app.example.com",
                "email": "you@example.com",
                "cli_token": "tokenage_cli_x",
                "ingest_token": "tokenage_ingest_x",
                "otlp_logs_endpoint": endpoint,
            }
        ),
        encoding="utf-8",
    )


def test_setup_wires_detected_agents_at_the_signed_in_collector(
    machine: Path, capsys
) -> None:
    _sign_in(machine)
    assert setup.run_setup(disable=False) == 0
    out = capsys.readouterr().out
    assert f"collector   {ENDPOINT}" in out
    assert "wired       codex, claude" in out

    claude = json.loads((machine / ".claude" / "settings.json").read_text())
    assert claude["env"]["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] == ENDPOINT
    # The token is required for an authenticated collector.
    assert (
        claude["env"]["OTEL_EXPORTER_OTLP_HEADERS"]
        == "x-tokenage-token=tokenage_ingest_x"
    )

    codex = (machine / ".codex" / "config.toml").read_text()
    assert ENDPOINT in codex
    assert "tokenage_ingest_x" in codex


def test_setup_is_idempotent(machine: Path) -> None:
    _sign_in(machine)
    assert setup.run_setup(disable=False) == 0
    claude_path = machine / ".claude" / "settings.json"
    first = claude_path.read_text()
    assert setup.run_setup(disable=False) == 0
    assert claude_path.read_text() == first


def test_setup_needs_a_collector(machine: Path, capsys) -> None:
    assert setup.run_setup(disable=False) == setup.EXIT_NOT_SIGNED_IN
    assert "login --server URL" in capsys.readouterr().err


def test_setup_refuses_without_an_ingest_token(machine: Path, capsys) -> None:
    path = machine / ".tokenage" / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"server_url": "https://app.example.com", "otlp_logs_endpoint": ENDPOINT}
        ),
        encoding="utf-8",
    )

    assert setup.run_setup(disable=False) == setup.EXIT_NOT_SIGNED_IN
    assert "tokenage login" in capsys.readouterr().err
    assert not (machine / ".claude" / "settings.json").exists()


def test_setup_disable_removes_only_our_keys(machine: Path, capsys) -> None:
    _sign_in(machine)
    settings = machine / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps({"model": "opus", "env": {"MY_OWN": "keep"}}), encoding="utf-8"
    )
    assert setup.run_setup(disable=False) == 0
    assert setup.run_setup(disable=True) == 0
    assert "un-wired" in capsys.readouterr().out
    remaining = json.loads(settings.read_text())
    assert "hooks" not in remaining
    assert remaining == {"model": "opus", "env": {"MY_OWN": "keep"}}


@pytest.mark.parametrize("other_agent_detected", [False, True])
def test_setup_disable_removes_owned_agy_without_its_executable(
    machine, monkeypatch, other_agent_detected
):
    _sign_in(machine)
    target = Path(setup.agent_targets()["agy"])
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token="test", agents=["agy"]) == [
        "agy"
    ]
    monkeypatch.setattr(
        setup.shutil,
        "which",
        lambda name: (
            "/usr/bin/claude" if other_agent_detected and name == "claude" else None
        ),
    )
    assert setup.agent_path("agy") is None
    assert setup.run_setup(disable=True) == 0
    assert not target.exists()


def test_setup_disable_leaves_a_foreign_collector_alone(machine: Path, capsys) -> None:
    _sign_in(machine)
    settings = machine / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "OTEL_LOGS_EXPORTER": "otlp",
                    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://other:9999/v1/logs",
                }
            }
        ),
        encoding="utf-8",
    )
    assert setup.run_setup(disable=True) == 0
    assert "left alone" in capsys.readouterr().err
    assert "http://other:9999/v1/logs" in settings.read_text()


def test_setup_with_no_agents_is_not_a_failure(machine: Path, capsys) -> None:
    monkeypatch_which = setup.shutil.which
    setup.shutil.which = lambda name: None
    try:
        assert setup.run_setup(disable=False) == 0
    finally:
        setup.shutil.which = monkeypatch_which
    assert "No tracked agents detected" in capsys.readouterr().out


def test_setup_strips_a_stale_local_otlp_override(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-existing OTEL override must not beat the endpoint we are wiring."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "http://stale:1/v1/logs")
    _sign_in(machine)
    assert setup.run_setup(disable=False) == 0
    claude = json.loads((machine / ".claude" / "settings.json").read_text())
    assert claude["env"]["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] == ENDPOINT


def _sign_in_without_collector(home: Path) -> None:
    """A login made before the client started recording the collector."""
    path = home / ".tokenage" / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "server_url": "https://app.example.com",
                "email": "you@example.com",
                "cli_token": "tokenage_cli_x",
                "ingest_token": "tokenage_ingest_x",
            }
        ),
        encoding="utf-8",
    )


def test_signed_in_client_asks_the_server_where_its_collector_is(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the server knows its public collector URL."""
    _sign_in_without_collector(machine)
    requested: list[str] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "protocol_min": 1,
                "protocol_max": 1,
                "otlp_logs_endpoint": ENDPOINT,
            }

    def fake_get(url, **kwargs):
        requested.append(url)
        return FakeResponse()

    monkeypatch.setattr(auth.httpx, "get", fake_get)
    assert setup.run_setup(disable=False) == 0
    assert requested == ["https://app.example.com/version"]
    claude = json.loads((machine / ".claude" / "settings.json").read_text())
    assert claude["env"]["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] == ENDPOINT
    # And the answer is remembered, so later commands need no network.
    remembered = json.loads((machine / ".tokenage" / "credentials.json").read_text())[
        "otlp_logs_endpoint"
    ]
    assert remembered == ENDPOINT


@pytest.mark.parametrize("field", ["server_url", "cli_token"])
def test_collector_discovery_preserves_concurrent_login(machine, monkeypatch, field):
    _sign_in(machine)
    replacement = auth.load_credentials()
    replacement[field] += "-other"
    replacement["otlp_logs_endpoint"] = "https://other.example/otlp/v1/logs"

    def switch_login(url, **kwargs):
        auth.save_credentials(replacement)
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"otlp_logs_endpoint": "https://moved.example/otlp/v1/logs"},
        )

    monkeypatch.setattr(auth.httpx, "get", switch_login)
    assert auth.discover_collector() == replacement["otlp_logs_endpoint"]
    assert auth.load_credentials() == replacement


def test_setup_follows_a_moved_collector_and_falls_back_offline(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The collector moved from its own port to /otlp: setup must follow it."""
    _sign_in_without_collector(machine)
    auth.remember_collector("https://app.example.com:4002/v1/logs")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"otlp_logs_endpoint": ENDPOINT}

    requested: list[str] = []

    def fake_get(url, **kwargs):
        requested.append(url)
        return FakeResponse()

    # Asks the server the stored ingest token belongs to, never TOKENAGE_SERVER.
    monkeypatch.setenv("TOKENAGE_SERVER", "https://other.example.com")
    monkeypatch.setattr(auth.httpx, "get", fake_get)
    assert auth.discover_collector() == ENDPOINT
    assert requested == ["https://app.example.com/version"]
    assert auth.stored_collector() == ENDPOINT

    def offline(*a, **k):
        raise auth.httpx.ConnectError("down")

    monkeypatch.setattr(auth.httpx, "get", offline)
    assert auth.discover_collector() == ENDPOINT


def test_status_never_guesses_a_local_collector_when_signed_in_remotely(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local fallback here would point agents away from their own server."""
    _sign_in_without_collector(machine)
    server_root = machine / ".tokenage" / "src"
    (server_root / ".venv" / "bin").mkdir(parents=True)
    (server_root / ".venv" / "bin" / "python").write_text("#!/bin/sh\n")
    (server_root / ".venv" / "bin" / "python").chmod(0o755)
    monkeypatch.setenv("TOKENAGE_ROOT", str(server_root))
    (machine / ".tokenage" / "config.yaml").write_text(
        "server:\n  host: 127.0.0.1\n  api_port: 4102\n", encoding="utf-8"
    )

    assert setup.intended_endpoint() is None

    # And setup refuses rather than wiring the local collector.
    monkeypatch.setattr(
        auth.httpx,
        "get",
        lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("offline")),
    )
    assert setup.run_setup(disable=False) == 1
    assert not (machine / ".claude" / "settings.json").exists()


def test_logout_unwires_with_the_collector_it_recorded(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sign_in(machine)
    assert setup.run_setup(disable=False) == 0
    settings = machine / ".claude" / "settings.json"
    assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" in settings.read_text()

    assert auth.logout(keep_agents=False) == 0
    assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in settings.read_text()
    assert not (machine / ".tokenage" / "credentials.json").exists()


def test_setup_uses_explicit_agent_status(machine, monkeypatch):
    class Fake:
        code = 0

        def configure(self, *args):
            return self.code

    fake = Fake()
    monkeypatch.setattr(setup, "AGENT_MODULES", {"codex": fake, "claude": fake})
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token=None) == ["codex", "claude"]
    fake.code = 2
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token=None) == []


def test_setup_can_wire_again_after_disable(machine):
    _sign_in(machine)
    assert setup.run_setup(disable=False) == 0
    assert setup.run_setup(disable=True) == 0
    assert setup.run_setup(disable=False) == 0
    assert setup.read_agent_states(ENDPOINT)["codex"]["status"] == "ready"


def test_bare_plugin_entry_reports_not_configured(machine, monkeypatch):
    monkeypatch.setattr(setup, "agents_to_track", lambda: ["opencode"])
    path = machine / ".config" / "opencode" / "opencode.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"plugin": ["/old/tracker/plugins/opencode/dist/index.js"]})
    )
    state = setup.read_agent_states("http://localhost:4001/otlp/v1/logs")["opencode"]
    assert state["configured_endpoint"] is None
    assert state["status"] == "missing_config"


@pytest.mark.parametrize("legacy_login", [False, True])
def test_disable_unknown_collector_preserves_existing_settings(
    machine, legacy_login, capsys
):
    if legacy_login:
        _sign_in_without_collector(machine)
    claude = machine / ".claude" / "settings.json"
    codex = machine / ".codex" / "config.toml"
    claude.write_text(
        json.dumps({"env": {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": ENDPOINT}})
    )
    codex.write_text(f'[otel.exporter.otlp-http]\nendpoint = "{ENDPOINT}"\n')
    before = [path.read_bytes() for path in (claude, codex)]
    assert setup.run_setup(disable=True) == 1
    assert "collector unknown" in capsys.readouterr().err
    assert [path.read_bytes() for path in (claude, codex)] == before
    if legacy_login:
        assert auth.logout(keep_agents=False) == 0
        assert [path.read_bytes() for path in (claude, codex)] == before
        assert not (machine / ".tokenage" / "credentials.json").exists()


def test_disable_unknown_collector_removes_owned_hooks(machine, capsys):
    import tomllib

    from client import hooks

    _sign_in_without_collector(machine)
    claude = machine / ".claude" / "settings.json"
    codex = machine / ".codex" / "config.toml"
    env = {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": ENDPOINT}
    claude.write_text(
        json.dumps(
            {
                "env": env,
                "hooks": {
                    "SessionStart": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": hooks.hook_command("claude"),
                                }
                            ]
                        }
                    ]
                },
            }
        )
    )
    codex.write_text(
        f'[otel.exporter.otlp-http]\nendpoint = "{ENDPOINT}"\n\n'
        "[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\n"
        f'type = "command"\ncommand = {json.dumps(hooks.hook_command("codex"))}\n'
    )
    assert setup.run_setup(disable=True) == 1
    assert capsys.readouterr().err.count("warning: collector unknown") == 1
    assert json.loads(claude.read_text()) == {"env": env}
    after = tomllib.loads(codex.read_text())
    assert "SessionStart" not in after.get("hooks", {})
    assert after["otel"] == {"exporter": {"otlp-http": {"endpoint": ENDPOINT}}}


def test_disable_reports_agent_failures(machine, capsys):
    _sign_in(machine)
    (machine / ".codex" / "config.toml").write_text("[invalid")
    (machine / ".claude" / "settings.json").write_text("{invalid")
    assert setup.run_setup(disable=True) == 1
    output = capsys.readouterr()
    assert "un-wiring failed: codex, claude" in output.err
    assert "Nothing to un-wire" not in output.out


def test_logout_reports_cleanup_failure_after_removing_credentials(machine, capsys):
    _sign_in(machine)
    (machine / ".codex" / "config.toml").write_text("[invalid")
    assert auth.logout(keep_agents=False) == 1
    assert "Signed out, but agent cleanup failed" in capsys.readouterr().err
    assert not (machine / ".tokenage" / "credentials.json").exists()


def test_setup_does_not_create_client_config(machine: Path) -> None:
    _sign_in(machine)
    assert setup.run_setup(disable=False) == 0
    assert not (machine / ".tokenage" / "client.yaml").exists()


def test_setup_wires_only_the_agents_chosen_at_login(machine: Path, capsys) -> None:
    _sign_in(machine)
    config = machine / ".tokenage" / "client.yaml"
    config.write_text("# mine\nagents:\n- claude\nproxy:\n  port: 4500 # kept\n")
    setup.save_chosen_agents(["claude"])
    assert (
        config.read_text() == "# mine\nproxy:\n  port: 4500 # kept\nagents: [claude]\n"
    )
    assert config.stat().st_mode & 0o077 == 0

    assert setup.run_setup(disable=False) == 0
    assert "wired       claude" in capsys.readouterr().out
    assert not (machine / ".codex" / "config.toml").exists()

    # Nothing chosen: nothing wired, and that is not a failure.
    setup.save_chosen_agents([])
    assert setup.chosen_agents() == []
    assert setup.run_setup(disable=False) == 0
    assert "run tokenage login to choose" in capsys.readouterr().out


def test_saved_choice_only_marks_detected_agents_not_tracked(machine):
    _sign_in(machine)
    setup.save_chosen_agents(["claude"])

    states = setup.read_agent_states(ENDPOINT)
    assert states["codex"]["status"] == "not_tracked"
    assert states["opencode"]["status"] == "missing_config"
    assert states["kilo"]["status"] == "missing_config"


@pytest.mark.parametrize("foreign", [False, True])
def test_setup_stops_unselected_agents_only_at_our_collector(machine, capsys, foreign):
    _sign_in(machine)
    endpoint = "https://foreign.example/v1/logs" if foreign else ENDPOINT
    setup.wire_agents(logs_endpoint=endpoint, token="test", agents=["claude"])
    setup.save_chosen_agents(["codex"])
    assert setup.run_setup(disable=False) == 0
    env = json.loads((machine / ".claude/settings.json").read_text()).get("env", {})
    assert (env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") == endpoint) is foreign
    if not foreign:
        assert "stopped tracking: claude" in capsys.readouterr().out
    assert setup.read_agent_states(ENDPOINT)["claude"]["status"] == "not_tracked"


@pytest.mark.parametrize(
    "text",
    [
        "{agents: [claude], proxy: {port: 1}}\n",
        "{proxy: {port: 1}}\n",
        "---\nproxy:\n  port: 1\n...\n",
    ],
)
def test_save_choice_refuses_unsafe_yaml_splices(machine, text):
    _sign_in(machine)
    path = machine / ".tokenage/client.yaml"
    path.write_text(text)
    with pytest.raises(ValueError):
        setup.save_chosen_agents(["codex"])
    assert path.read_text() == text


def test_save_choice_refuses_symlinks_and_replaces_atomically(machine, monkeypatch):
    _sign_in(machine)
    path = machine / ".tokenage/client.yaml"
    target = machine / "private.yaml"
    target.write_text("proxy: {port: 1}\n")
    path.symlink_to(target)
    with pytest.raises(ValueError):
        setup.save_chosen_agents([])
    assert target.read_text() == "proxy: {port: 1}\n"
    path.unlink()
    path.write_text("proxy: {port: 1}\n")

    def fail_replace(source, destination):
        assert Path(source).parent == path.parent
        assert Path(source).stat().st_mode & 0o777 == 0o600
        raise OSError("interrupted")

    monkeypatch.setattr(setup.os, "replace", fail_replace)
    with pytest.raises(OSError):
        setup.save_chosen_agents([])
    assert path.read_text() == "proxy: {port: 1}\n"
    assert list(path.parent.glob(".client-*")) == []


@pytest.mark.parametrize("wired", [False, True])
def test_health_without_saved_choice_preserves_off_path_agent_state(
    machine, monkeypatch, wired
):
    if wired:
        setup.wire_agents(logs_endpoint=ENDPOINT, token="test", agents=["claude"])
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup.chosen_agents() is None
    state = setup.read_agent_states(ENDPOINT)["claude"]
    assert state["status"] == ("ready" if wired else "missing_config")
    assert state["endpoint_matches"] is wired


def test_stop_untracked_agents_removes_the_disabled_agy_plugin(machine, monkeypatch):
    target = Path(setup.agent_targets()["agy"])
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token="test", agents=["agy"]) == [
        "agy"
    ]
    (target.parent.parent / "config.json").write_text(
        json.dumps({"plugins": {"tokenage": {"enabled": False}}})
    )
    monkeypatch.setattr(
        setup.shutil, "which", lambda name: "/usr/bin/agy" if name == "agy" else None
    )
    assert setup.read_agent_states(ENDPOINT)["agy"]["configured_endpoint"] is None
    setup.stop_untracked_agents([], ENDPOINT)
    assert not target.exists()


def test_stop_untracked_agents_sweeps_agy_plugin_without_the_executable(machine):
    target = Path(setup.agent_targets()["agy"])
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token="test", agents=["agy"]) == [
        "agy"
    ]
    assert "agy" not in setup.installed_agents()  # No agy on PATH in this fixture.
    setup.stop_untracked_agents([], ENDPOINT)
    assert not target.exists()


def test_disable_with_unreadable_credentials_still_unwires_owned_agy(machine, capsys):
    from client import otlp_spool

    target = Path(setup.agent_targets()["agy"])
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token="test", agents=["agy"]) == [
        "agy"
    ]
    spool = otlp_spool.spool_dir()
    spool.mkdir(parents=True)
    (spool / "leftover.json").write_text('{"resourceLogs":[]}')
    credentials = machine / ".tokenage" / "credentials.json"
    credentials.parent.mkdir(parents=True, exist_ok=True)
    credentials.write_text("{not json")

    # Malformed credentials mean an unknown collector, not an aborted disable.
    assert setup.run_setup(disable=True) == 1
    assert not target.exists()
    assert list(spool.iterdir()) == []
    assert "collector unknown" in capsys.readouterr().err


@pytest.mark.parametrize("endpoint", [None, "https://other.example/v1/logs"])
def test_stop_untracked_agents_is_quiet_without_our_endpoint(machine, capsys, endpoint):
    if endpoint:
        setup.wire_agents(logs_endpoint=endpoint, token="test", agents=["claude"])
    capsys.readouterr()
    setup.stop_untracked_agents([], ENDPOINT)
    setup.stop_untracked_agents([], ENDPOINT)
    output = capsys.readouterr()
    assert output.out == output.err == ""


@pytest.mark.parametrize("starts,answers", [(False, True), (True, False), (True, True)])
def test_setup_checks_service_and_relay(
    machine, trae_config, monkeypatch, starts, answers
):
    from client import relay, service
    from client.paths import relay_endpoint

    _record_relay()
    _sign_in(machine)
    running = []
    monkeypatch.setattr(service, "_manager", lambda: "systemd")
    monkeypatch.setattr(service, "_manager_active", lambda manager: bool(running))
    monkeypatch.setattr(
        service, "start", lambda: running.append(True) or 0 if starts else 1
    )
    monkeypatch.setattr(
        relay, "live_port", lambda: paths.relay_port() if running and answers else None
    )
    if not answers:
        monkeypatch.setattr(setup, "RELAY_WAIT_SECONDS", 0)
    targets = setup.agent_targets()
    for name in setup.NATIVE_AGENTS:
        setup.AGENT_MODULES[name].configure(targets[name], ENDPOINT, "old-token")
    assert setup.run_setup(disable=False) == 0
    local = starts and answers
    expected = relay_endpoint() if local else ENDPOINT
    states = setup.read_agent_states(ENDPOINT)
    for name in setup.NATIVE_AGENTS:
        content = Path(targets[name]).read_text()
        assert states[name]["configured_endpoint"] == expected
        assert "old-token" not in content
        assert ("tokenage_ingest_x" in content) is not local
    if local:
        settings = Path(targets["claude"])
        data = json.loads(settings.read_text())
        data["env"]["ANTHROPIC_BASE_URL"] = "https://gateway.example.com"
        settings.write_text(json.dumps(data))
        config = Path(targets["codex"])
        config.write_text(
            'openai_base_url = "https://gateway.example.com"\n' + config.read_text()
        )
        service._refresh_providers(service.health_payload()["agents"])
        assert "tokenage.base_url_host=gateway.example.com" in settings.read_text()
        assert "x-tokenage-base-url-host" in config.read_text()
        assert relay_endpoint() in config.read_text()
    assert auth.logout(keep_agents=False) == 0
    for name in setup.NATIVE_AGENTS:
        assert expected not in Path(targets[name]).read_text()


@pytest.mark.parametrize("port", [19438, None])
def test_service_update_waits_for_relay_and_keeps_wiring_on_timeout(
    machine, monkeypatch, port
):
    from unittest.mock import Mock

    from client import relay, service

    _sign_in(machine)
    _record_relay()
    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1")
    monkeypatch.setattr(
        service, "service_status", lambda: pytest.fail("service manager")
    )
    monkeypatch.setattr(setup, "discover_collector", lambda: ENDPOINT)
    monkeypatch.setattr(setup, "agents_to_track", lambda: ["claude"])
    settings = machine / ".claude" / "settings.json"
    original = json.dumps(
        {
            "env": {
                "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": paths.relay_endpoint(19437),
            }
        }
    )
    settings.write_text(original)
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, setup.RELAY_WAIT_SECONDS]
    monkeypatch.setattr(setup, "time", clock)
    # The untracked-agent sweep probes the recorded relay before setup waits.
    probe = Mock(side_effect=[None, None, port])
    monkeypatch.setattr(relay, "live_port", probe)
    assert setup.run_setup(disable=False) == 0
    assert probe.call_count == 3
    if port is None:
        assert settings.read_text() == original
    else:
        assert paths.relay_endpoint(port) in settings.read_text()


def test_setup_waits_for_new_port_and_respects_stopped_unit(
    machine, monkeypatch, capsys
):
    from unittest.mock import Mock

    from client import paths, relay, service

    _sign_in(machine)
    monkeypatch.setattr(service, "_manager", lambda: "systemd")
    monkeypatch.setattr(service, "_manager_active", lambda manager: False)
    service.unit_path().parent.mkdir(parents=True)
    service.unit_path().touch()
    monkeypatch.setattr(
        service, "start", lambda: pytest.fail("re-enabled stopped unit")
    )
    assert setup._available_relay(start_service=True) is None
    monkeypatch.setattr(service, "_manager_active", lambda manager: True)
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 29.9]
    monkeypatch.setattr(setup, "time", clock)
    ports = iter([None, None, 19438])
    monkeypatch.setattr(relay, "live_port", lambda: next(ports))
    assert setup._available_relay(start_service=True) == paths.relay_endpoint(19438)
    assert capsys.readouterr().out.count("Waiting for the local OTLP relay") == 1

    clock.monotonic.side_effect = [0, 30]
    monkeypatch.setattr(relay, "live_port", lambda: None)
    clock.sleep.reset_mock()
    assert setup._available_relay(start_service=True) is None
    clock.sleep.assert_not_called()
    output = capsys.readouterr()
    assert "Waiting for the local OTLP relay" not in output.out
    assert "Agents export directly" in output.err
    assert "tokenage client restart" in output.err


def test_service_leaves_direct_endpoints_alone_without_opt_in(
    machine, trae_config, monkeypatch
):
    from client import relay, service

    _record_relay()
    _sign_in(machine)
    for name in setup.NATIVE_AGENTS:
        setup.AGENT_MODULES[name].configure(
            setup.agent_targets()[name], ENDPOINT, "old-token"
        )
    monkeypatch.setattr(relay, "live_port", paths.relay_port)
    service._reconcile_relay()
    states = setup.read_agent_states(ENDPOINT)
    for name in setup.NATIVE_AGENTS:
        assert states[name]["configured_endpoint"] == ENDPOINT


def test_service_repairs_wiring_and_restores_direct_after_stop(
    machine, trae_config, monkeypatch
):
    from subprocess import CompletedProcess

    from client import paths, relay, service, status

    _record_relay()
    _sign_in(machine)
    assert setup.run_setup(disable=False) == 0
    monkeypatch.setattr(service, "_report_once", lambda *_: None)
    targets = [Path(setup.agent_targets()[name]) for name in setup.NATIVE_AGENTS]

    def direct():
        for path in targets:
            assert (
                ENDPOINT in path.read_text() and "tokenage_ingest_x" in path.read_text()
            )

    direct()
    monkeypatch.setattr(relay, "live_port", paths.relay_port)
    service._check_once({})
    for path in targets:
        assert (
            paths.relay_endpoint() in path.read_text()
            and "tokenage_ingest_x" not in path.read_text()
        )
    before = [p.stat().st_mtime_ns for p in targets]
    service._check_once({})
    assert [p.stat().st_mtime_ns for p in targets] == before
    monkeypatch.setattr(relay, "live_port", lambda: None)
    data = status.collect()
    assert data["relay"]["state"] == "stopped" and not status.is_healthy(data)
    service._check_once({})
    direct()
    monkeypatch.setattr(relay, "live_port", paths.relay_port)
    service._check_once({})
    monkeypatch.setattr(service, "_manager", lambda: "systemd")

    def stop_unit(cmd):
        assert all(paths.relay_endpoint() in p.read_text() for p in targets)
        return CompletedProcess(cmd, 0)

    monkeypatch.setattr(service, "_run", stop_unit)
    assert service.stop() == 0
    direct()
    service._check_once({})
    assert all(paths.relay_endpoint() in p.read_text() for p in targets)


@pytest.mark.parametrize(
    "agent,proxy",
    [
        ("codex", "HTTP_PROXY"),
        ("codex", "all_proxy"),
        ("traex", "HTTP_PROXY"),
        ("traex", "all_proxy"),
    ],
)
def test_codex_proxy_choice_survives_service_environment(
    machine, trae_config, monkeypatch, capsys, proxy, agent
):
    from client import paths, relay, service, status

    _record_relay()
    _sign_in(machine)
    monkeypatch.setattr(relay, "live_port", paths.relay_port)
    monkeypatch.setenv(proxy, "http://proxy.invalid")
    setup.relay_opt_in(agent).touch()
    assert setup.run_setup(disable=False) == 0
    assert not setup.relay_opt_in(agent).exists()
    assert "NO_PROXY" in capsys.readouterr().out
    monkeypatch.delenv(proxy)
    service._reconcile_relay()
    data = status.collect()
    assert setup.proxy_notice(agent) in status.render(data)
    assert data["agents"][agent]["configured_endpoint"] == ENDPOINT
    assert data["agents"]["claude"]["configured_endpoint"] == paths.relay_endpoint()
    monkeypatch.setenv(proxy, "http://proxy.invalid")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "localhost, 127.0.0.1")
    assert setup.run_setup(disable=False) == 0
    # Codex reads NO_PROXY by presence, so an empty NO_PROXY hides no_proxy and
    # its unstripped export would go through the proxy: keep it direct.
    assert setup.codex_direct_marker(agent).exists()
    assert status.collect()["agents"][agent]["configured_endpoint"] == ENDPOINT
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    assert setup.run_setup(disable=False) == 0
    assert not setup.codex_direct_marker(agent).exists()
    assert setup.relay_opt_in(agent).exists()


def test_https_proxy_keeps_relay_and_hides_stale_notices(
    machine, trae_config, monkeypatch
):
    from client import relay, status

    _record_relay()
    _sign_in(machine)
    monkeypatch.setattr(relay, "live_port", paths.relay_port)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    assert setup.run_setup(disable=False) == 0
    for name in setup.CODEX_AGENTS:
        assert setup.relay_opt_in(name).exists()
        setup.codex_direct_marker(name).touch()
    data = status.collect()
    for name in setup.CODEX_AGENTS:
        assert data["agents"][name]["status"] == "ready"
        assert data["agents"][name]["configured_endpoint"] == paths.relay_endpoint()
        assert f"{name}_notice" not in data


@pytest.mark.parametrize("disable", [True, False])
def test_proxy_direct_markers_follow_successful_wiring(
    trae_config, monkeypatch, disable
):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid")
    monkeypatch.setattr(
        setup, "_available_relay", lambda **kw: pytest.fail("unexpected relay lookup")
    )
    trae_config.write_text("[invalid")
    agents = list(setup.CODEX_AGENTS)
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token="secret", agents=agents) == [
        "codex"
    ]
    assert not setup.codex_direct_marker("traex").exists()
    trae_config.write_text("")
    assert (
        setup.wire_agents(logs_endpoint=ENDPOINT, token="secret", agents=agents)
        == agents
    )
    assert all(setup.codex_direct_marker(name).exists() for name in agents)
    wired_config = trae_config.read_text()
    trae_config.write_text("[invalid")
    assert (
        setup.wire_agents(logs_endpoint=ENDPOINT, token="secret", agents=["traex"])
        == []
    )
    assert setup.codex_direct_marker("traex").exists()
    trae_config.write_text(wired_config)
    if disable:
        setup.disable_agents(expected_endpoint=ENDPOINT)
    else:
        setup.stop_untracked_agents([], ENDPOINT)
    assert not any(setup.codex_direct_marker(name).exists() for name in agents)


def test_disable_stale_relay_when_signed_out(machine, trae_config, capsys):
    from client.paths import relay_endpoint, relay_state_path

    auth.save_private_object(relay_state_path(), {"port": 12346, "history": [12345]})
    endpoint = relay_endpoint(12345)
    setup.wire_agents(logs_endpoint=endpoint, token=None)
    assert setup.read_agent_states(None)["claude"]["status"] == "configured"
    assert setup.run_setup(disable=True) == 0
    assert "collector unknown" not in capsys.readouterr().err
    for name in setup.NATIVE_AGENTS:
        assert endpoint not in Path(setup.agent_targets()[name]).read_text()


@pytest.mark.parametrize("port", [4318, paths.DEFAULT_RELAY_PORT])
def test_user_loopback_collector_survives_maintenance(
    machine, trae_config, monkeypatch, port
):
    from client import relay, service

    _sign_in(machine)
    endpoint = paths.relay_endpoint(port)
    claude = machine / ".claude/settings.json"
    codex = machine / ".codex/config.toml"
    claude.write_text(
        json.dumps(
            {
                "env": {
                    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": endpoint,
                    "OTEL_EXPORTER_OTLP_HEADERS": "auth=private",
                    "OTEL_LOG_USER_PROMPTS": "1",
                }
            }
        )
    )
    codex.write_text(
        f'[otel.exporter.otlp-http]\nendpoint = "{endpoint}"\nheaders = {{auth = "private"}}\n'
    )
    trae_config.write_bytes(codex.read_bytes())
    before = [p.read_bytes() for p in (claude, codex, trae_config)]
    monkeypatch.setattr(relay, "live_port", paths.relay_port)
    service._reconcile_relay()
    service._reconcile_relay(stopping=True)
    for name in setup.NATIVE_AGENTS:
        assert not setup.AGENT_MODULES[name].refresh_provider(
            setup.agent_targets()[name], ENDPOINT
        )
    setup.stop_untracked_agents([], ENDPOINT)
    setup.disable_agents(expected_endpoint=ENDPOINT)
    assert [p.read_bytes() for p in (claude, codex, trae_config)] == before


def test_signed_out_stop_removes_relay(machine, trae_config, monkeypatch, capsys):
    from client import paths, relay, service

    _record_relay()
    _sign_in(machine)
    monkeypatch.setattr(relay, "live_port", paths.relay_port)
    assert setup.run_setup(disable=False) == 0
    assert auth.logout(keep_agents=True) == 0
    assert "drop usage until sign-in" in capsys.readouterr().err
    service._reconcile_relay(stopping=True)
    for name in setup.NATIVE_AGENTS:
        assert (
            paths.relay_endpoint() not in Path(setup.agent_targets()[name]).read_text()
        )


def test_setup_opts_in_during_outage(machine, trae_config, monkeypatch):
    _sign_in(machine)
    monkeypatch.setattr(setup, "_available_relay", lambda **kw: None)
    setup.relay_opt_in("claude").touch()
    assert setup.run_setup(disable=False) == 0
    assert setup.relay_opt_in("claude").exists()
    assert setup.relay_opt_in("codex").exists()
    assert setup.relay_opt_in("traex").exists()
    setup.stop_untracked_agents(["codex"], ENDPOINT)
    assert not setup.relay_opt_in("claude").exists()


@pytest.mark.parametrize("name", ["codex", "traex"])
def test_finish_login_respects_direct_setup_during_relay_wait(
    machine, trae_config, monkeypatch, name
):
    _record_relay()
    target = Path(setup.agent_targets()[name])
    setup.AGENT_MODULES[name].configure(target, ENDPOINT, "secret")
    direct = target.read_text()

    def available_relay(*, start_service):
        setup.codex_direct_marker(name).touch()
        return paths.relay_endpoint()

    monkeypatch.setattr(setup, "_available_relay", available_relay)
    setup.finish_login_relay([name], ENDPOINT)
    assert setup.codex_direct_marker(name).exists()
    assert target.read_text() == direct
    assert not setup.relay_opt_in(name).exists()


def test_finish_login_marks_only_confirmed_relay(machine, trae_config, monkeypatch):
    _record_relay()
    relay = paths.relay_endpoint()
    monkeypatch.setattr(setup, "_available_relay", lambda **kw: relay)
    for name in setup.NATIVE_AGENTS:
        target = setup.agent_targets()[name]
        module = setup.AGENT_MODULES[name]
        module.configure(target, "https://other.example/v1/logs", None)
        setup.finish_login_relay([name], ENDPOINT)
        assert not setup.relay_opt_in(name).exists()
        module.configure(target, relay, None)
        setup.finish_login_relay([name], ENDPOINT)
        assert setup.relay_opt_in(name).exists()


def test_disable_holds_wiring_lock(machine, monkeypatch):
    fcntl = pytest.importorskip("fcntl")

    def disable(*args):
        with (paths.tracker_home() / "wiring.lock").open() as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return setup.DONE

    monkeypatch.setattr(setup.AGENT_MODULES["claude"], "disable", disable)
    assert "claude" in setup.disable_agents(expected_endpoint=ENDPOINT).removed


@pytest.mark.parametrize(
    "field,service",
    [
        ("cli_token", True),
        ("server_url", False),
        ("ingest_token", False),
        (None, False),
    ],
)
def test_setup_stops_when_login_changes_during_relay_wait(
    machine, monkeypatch, field, service
):
    _sign_in(machine)
    monkeypatch.setattr(setup, "discover_collector", lambda: ENDPOINT)
    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1" if service else "0")

    def switch(**kwargs):
        if field:
            auth.save_credentials({**auth.load_credentials(), field: "replacement"})
        else:
            auth.clear_credentials()
        return paths.relay_endpoint(19437)

    monkeypatch.setattr(setup, "_available_relay", switch)
    expected = int(not service) if field else setup.EXIT_NOT_SIGNED_IN
    assert setup.run_setup(disable=False) == expected
    assert not (machine / ".claude/settings.json").exists()
    assert not (machine / ".codex/config.toml").exists()


def test_service_setup_skips_replacement_login(machine, monkeypatch):
    from client.update_notice import update_binding

    _sign_in(machine)
    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1")
    monkeypatch.setenv(
        "TOKENAGE_UPDATE_BINDING", update_binding("https://app.example.com", "old")
    )
    monkeypatch.setattr(setup, "discover_collector", lambda: pytest.fail("wrong login"))
    assert setup.run_setup(disable=False) == 0
    assert not (machine / ".claude/settings.json").exists()


@pytest.mark.parametrize("previous", [None, "https://old.example.com/otlp/v1/logs"])
def test_service_timeout_refreshes_direct_and_unwired_agents(
    machine, monkeypatch, previous
):
    _sign_in(machine)
    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1")
    monkeypatch.setattr(setup, "discover_collector", lambda: ENDPOINT)
    monkeypatch.setattr(setup, "_available_relay", lambda **kwargs: None)
    settings = machine / ".claude/settings.json"
    if previous:
        assert setup.claude.configure(settings, previous, "old-token") == setup.DONE
    assert setup.run_setup(disable=False) == 0
    assert ENDPOINT in settings.read_text()
    assert "tokenage_ingest_x" in settings.read_text()
    assert setup.relay_opt_in("claude").exists()


@pytest.mark.parametrize("agent", ["codex", "traex"])
def test_service_setup_honors_proxy_marker_with_live_relay(
    machine, trae_config, monkeypatch, agent
):
    _sign_in(machine)
    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1")
    monkeypatch.setattr(setup, "discover_collector", lambda: ENDPOINT)
    monkeypatch.setattr(
        setup, "_available_relay", lambda **kwargs: paths.relay_endpoint(19437)
    )
    marker = setup.codex_direct_marker(agent)
    marker.touch()
    assert setup.run_setup(disable=False) == 0
    assert marker.exists()
    assert setup.read_agent_states(None)[agent]["configured_endpoint"] == ENDPOINT
    assert not setup.relay_opt_in(agent).exists()


@pytest.mark.parametrize("agent", ["codex", "traex"])
def test_service_setup_skips_relay_for_marked_agent(
    machine, trae_config, monkeypatch, agent
):
    _sign_in(machine)
    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1")
    monkeypatch.setattr(setup, "agents_to_track", lambda: [agent])
    monkeypatch.setattr(setup, "discover_collector", lambda: ENDPOINT)
    monkeypatch.setattr(
        setup, "_available_relay", lambda **kwargs: pytest.fail("relay wait")
    )
    setup.codex_direct_marker(agent).touch()
    assert setup.run_setup(disable=False) == 0
    assert setup.read_agent_states(None)[agent]["configured_endpoint"] == ENDPOINT


@pytest.mark.parametrize("result,expected", [(setup.SKIPPED, 0), (setup.FAILED, 1)])
def test_service_setup_mixed_results(machine, monkeypatch, result, expected):
    _sign_in(machine)
    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1")
    monkeypatch.setattr(setup, "discover_collector", lambda: ENDPOINT)
    monkeypatch.setattr(setup, "_available_relay", lambda **kwargs: None)
    monkeypatch.setattr(setup.codex, "configure", lambda *args: result)
    assert setup.run_setup(disable=False) == expected
    assert ENDPOINT in (machine / ".claude/settings.json").read_text()
