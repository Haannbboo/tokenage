"""The per-device client service and its health payload.

These are the tests that used to live in ``tests/test_local_setup_health.py``:
agent detection and wiring now belong to the client, not the server.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from client import service, setup
from protocol.device_status import DeviceStatusReport

REPO_ROOT = Path(__file__).resolve().parents[2]
ENDPOINT = "http://localhost:4001/otlp/v1/logs"


@pytest.fixture
def device_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A device home with a recorded collector and no detected agents."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOKENAGE_HOME", str(home / ".tokenage"))
    monkeypatch.setenv("TOKENAGE_CLIENT_COMMIT", "a" * 40)
    monkeypatch.delenv("TOKENAGE_ROOT", raising=False)
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    # These tests isolate wiring diagnostics from the login selection policy.
    monkeypatch.setattr(setup, "agents_to_track", lambda: list(setup.AGENT_MODULES))
    _write_json(
        home / ".tokenage" / "credentials.json",
        {"otlp_logs_endpoint": ENDPOINT},
    )
    return home


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_json(path: Path, data) -> None:
    _write(path, json.dumps(data))


def _counts(payload: dict) -> tuple[int, int]:
    """(configured, matching) agent counts."""
    agents = payload["agents"].values()
    return (
        sum(1 for agent in agents if agent["configured"]),
        sum(1 for agent in agents if agent["endpoint_matches"] is True),
    )


def _claude_env(endpoint: str | None, **extra: str) -> str:
    env = {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "API_KEY": "super-secret",
        **extra,
    }
    if endpoint is not None:
        env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = endpoint
    return json.dumps({"env": env})


def test_health_reports_agent_otlp_config_status(
    device_home: Path,
) -> None:
    _write(device_home / ".claude" / "settings.json", _claude_env(ENDPOINT))
    _write(
        device_home / ".codex" / "config.toml",
        """[otel]
enabled = true
[otel.exporter.otlp-http]
endpoint = "http://localhost:9999/v1/logs"
protocol = "json"
api_key = "super-secret"
""",
    )

    payload = service.health_payload()

    assert set(payload["agents"]) == set(setup.AGENT_MODULES)
    assert _counts(payload) == (2, 1)
    assert payload["agents"]["claude"]["expected_endpoint"] == ENDPOINT

    agents = payload["agents"]
    assert agents["claude"]["configured"] is True
    assert agents["claude"]["endpoint_matches"] is True
    assert agents["claude"]["configured_endpoint"] == ENDPOINT
    assert agents["codex"]["configured"] is True
    assert agents["codex"]["endpoint_matches"] is False
    assert agents["codex"]["configured_endpoint"] == "http://localhost:9999/v1/logs"
    assert agents["kilo"]["status"] == "missing_config"
    assert agents["kilo"]["configured"] is False
    assert agents["kilo"]["configured_endpoint"] is None
    assert agents["kilo"]["endpoint_matches"] is False
    assert "gemini" not in agents

    text = json.dumps(payload)
    assert "super-secret" not in text
    assert "api_key" not in text.lower()


def test_health_accepts_codex_otlp_http_enabled(device_home: Path) -> None:
    _write(
        device_home / ".codex" / "config.toml",
        """[otel]
environment = "dev"
[otel.exporter]
[otel.exporter.otlp-http]
endpoint = "http://localhost:4001/otlp/v1/logs"
enabled = true
api_key = "super-secret"
""",
    )

    payload = service.health_payload()

    assert _counts(payload) == (1, 1)
    assert payload["agents"]["codex"]["configured"] is True
    assert payload["agents"]["codex"]["endpoint_matches"] is True
    assert payload["agents"]["codex"]["configured_endpoint"] == ENDPOINT
    assert "super-secret" not in json.dumps(payload)


def test_health_accepts_codex_endpoint_only_otlp_http_config(
    device_home: Path,
) -> None:
    _write(
        device_home / ".codex" / "config.toml",
        """[otel]
environment = "dev"

[otel.exporter]
[otel.exporter.otlp-http]
endpoint = "http://localhost:4001/otlp/v1/logs"
protocol = "json"

[plugins."superpowers@openai-curated"]
enabled = true
""",
    )

    payload = service.health_payload()

    assert _counts(payload) == (1, 1)
    assert payload["agents"]["codex"]["configured"] is True
    assert payload["agents"]["codex"]["endpoint_matches"] is True


def test_health_rejects_codex_otel_explicit_false(device_home: Path) -> None:
    _write(
        device_home / ".codex" / "config.toml",
        """[otel]
enabled = false

[otel.exporter.otlp-http]
endpoint = "http://localhost:4001/otlp/v1/logs"
protocol = "json"
""",
    )

    payload = service.health_payload()

    assert _counts(payload) == (0, 0)
    assert payload["agents"]["codex"]["configured"] is False
    assert payload["agents"]["codex"]["endpoint_matches"] is False
    assert payload["agents"]["codex"]["configured_endpoint"] == ENDPOINT
    assert payload["agents"]["codex"]["status"] == "missing_config"


def test_health_rejects_codex_otlp_http_explicit_false(device_home: Path) -> None:
    _write(
        device_home / ".codex" / "config.toml",
        """[otel]
environment = "dev"

[otel.exporter.otlp-http]
enabled = false
endpoint = "http://localhost:4001/otlp/v1/logs"
protocol = "json"
""",
    )

    payload = service.health_payload()

    assert _counts(payload) == (0, 0)
    assert payload["agents"]["codex"]["configured"] is False
    assert payload["agents"]["codex"]["endpoint_matches"] is False
    assert payload["agents"]["codex"]["status"] == "missing_config"


def test_health_payload_round_trips_the_protocol_model(device_home: Path) -> None:
    payload = service.health_payload()

    report = DeviceStatusReport.model_validate(payload)

    assert report.model_dump(mode="json") == payload
    assert "installation_key" not in payload


def test_health_handles_missing_agent_configs(device_home: Path) -> None:
    payload = service.health_payload()

    assert set(payload["agents"]) == set(setup.AGENT_MODULES)
    assert _counts(payload) == (0, 0)
    for agent in payload["agents"].values():
        assert agent["configured"] is False
        assert agent["endpoint_matches"] is False
        assert agent["configured_endpoint"] is None
        assert agent["status"] == "missing_config"
    assert payload["agents"]["kilo"]["expected_endpoint"] == ENDPOINT


def test_health_detects_claude_endpoint_without_protocol_key(
    device_home: Path,
) -> None:
    _write(
        device_home / ".claude" / "settings.json",
        json.dumps(
            {
                "env": {
                    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                    "OTEL_LOGS_EXPORTER": "otlp",
                    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": ENDPOINT,
                }
            }
        ),
    )
    payload = service.health_payload()
    assert payload["agents"]["claude"]["status"] == "ready"


def test_health_opencode_ready(device_home: Path) -> None:
    config_path = device_home / ".config" / "opencode" / "opencode.json"
    _write_json(
        config_path,
        {
            "plugin": [
                [
                    "/some/path/plugins/opencode/dist/index.js",
                    {"endpoint": ENDPOINT},
                ]
            ]
        },
    )

    agent = service.health_payload()["agents"]["opencode"]

    assert agent["status"] == "ready"
    assert agent["configured"] is True
    assert agent["endpoint_matches"] is True


def test_health_opencode_missing(device_home: Path) -> None:
    agent = service.health_payload()["agents"]["opencode"]
    assert agent["status"] == "missing_config"
    assert agent["configured"] is False


def test_health_opencode_wrong_endpoint(device_home: Path) -> None:
    config_path = device_home / ".config" / "opencode" / "opencode.json"
    _write_json(
        config_path,
        {
            "plugin": [
                [
                    "/some/path/plugins/opencode/dist/index.js",
                    {"endpoint": "http://localhost:9999/v1/logs"},
                ]
            ]
        },
    )

    agent = service.health_payload()["agents"]["opencode"]

    assert agent["status"] == "wrong_endpoint"
    assert agent["configured"] is True
    assert agent["endpoint_matches"] is False


def test_health_opencode_bare_plugin_is_not_configured(
    device_home: Path,
) -> None:
    expected = "http://localhost:4102/v1/logs"
    _write_json(
        device_home / ".tokenage" / "credentials.json",
        {"otlp_logs_endpoint": expected},
    )
    config_path = device_home / ".config" / "opencode" / "opencode.json"
    _write_json(config_path, {"plugin": ["/some/path/plugins/opencode/dist/index.js"]})

    agent = service.health_payload()["agents"]["opencode"]

    assert agent["status"] == "missing_config"
    assert agent["configured"] is False
    assert agent["configured_endpoint"] is None
    assert agent["expected_endpoint"] == expected


def test_health_opencode_ignores_kilo_plugin(device_home: Path) -> None:
    config_path = device_home / ".config" / "opencode" / "opencode.json"
    _write_json(
        config_path,
        {
            "plugin": [
                [
                    "/some/path/plugins/kilo/dist/index.js",
                    {"endpoint": ENDPOINT},
                ]
            ]
        },
    )

    agent = service.health_payload()["agents"]["opencode"]

    assert agent["status"] == "missing_config"
    assert agent["configured"] is False
    assert agent["endpoint_matches"] is False
    assert agent["configured_endpoint"] is None


def test_health_kilo_ready(device_home: Path) -> None:
    config_path = device_home / ".config" / "kilo" / "opencode.json"
    _write_json(
        config_path,
        {"plugin": [["/some/path/plugins/kilo/dist/index.js", {"endpoint": ENDPOINT}]]},
    )

    agent = service.health_payload()["agents"]["kilo"]

    assert agent["status"] == "ready"
    assert agent["configured"] is True
    assert agent["endpoint_matches"] is True
    assert agent["configured_endpoint"] == ENDPOINT


def test_health_kilo_wrong_endpoint(device_home: Path) -> None:
    config_path = device_home / ".config" / "kilo" / "opencode.json"
    _write_json(
        config_path,
        {
            "plugin": [
                [
                    "/some/path/plugins/kilo/dist/index.js",
                    {"endpoint": "http://localhost:9999/v1/logs"},
                ]
            ]
        },
    )

    agent = service.health_payload()["agents"]["kilo"]

    assert agent["status"] == "wrong_endpoint"
    assert agent["configured"] is True
    assert agent["endpoint_matches"] is False
    assert agent["configured_endpoint"] == "http://localhost:9999/v1/logs"


# --------------------------------------------------------------- service lifecycle


class FakeManager:
    """Records the systemctl/launchctl calls; ``fail`` makes matching ones exit 1."""

    def __init__(self, fail: tuple[str, ...] = ()) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, cmd):
        self.calls.append(cmd)
        code = 1 if any(word in cmd for word in self.fail) else 0
        return subprocess.CompletedProcess(cmd, code, "", "boom" if code else "")


@pytest.fixture
def managed(device_home: Path, monkeypatch: pytest.MonkeyPatch):
    def install(manager: str | None, **kwargs) -> FakeManager:
        fake = FakeManager(**kwargs)
        monkeypatch.setattr(service, "_run", fake)
        monkeypatch.setattr(service, "_manager", lambda: manager)
        return fake

    launcher = device_home / "bin" / "tokenage"
    _write(launcher, "#!/bin/sh\n")
    monkeypatch.setattr(service, "_launcher", lambda: launcher)
    monkeypatch.setenv("TOKENAGE_ROOT", "/dev/checkout")
    monkeypatch.setenv("PATH", "/home/u/.local/bin:/usr/bin")
    monkeypatch.setattr(service, "PROXY_WAIT_SECONDS", 0)
    install.launcher = launcher
    return install


def test_systemd_start_writes_unit_and_enables(managed, device_home, capsys) -> None:
    fake = managed("systemd")
    assert service.start() == 0
    unit = service.unit_path().read_text()
    assert f'ExecStart="{managed.launcher}" client run' in unit
    assert f'Environment="TOKENAGE_HOME={device_home / ".tokenage"}"' in unit
    assert 'Environment="TOKENAGE_ROOT=/dev/checkout"' in unit
    # The manager's bare PATH would hide agents in ~/.local/bin.
    assert 'Environment="PATH=/home/u/.local/bin:/usr/bin"' in unit
    assert "Restart=on-failure" in unit
    assert "WantedBy=default.target" in unit
    assert fake.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", service.UNIT_NAME],
        ["systemctl", "--user", "restart", service.UNIT_NAME],
    ]
    assert "started" in capsys.readouterr().out


def test_systemd_start_is_idempotent_when_unit_unchanged(managed) -> None:
    fake = managed("systemd")
    service.start()
    fake.calls.clear()
    assert service.start() == 0
    assert fake.calls == [["systemctl", "--user", "enable", "--now", service.UNIT_NAME]]
    fake.calls.clear()
    assert service.restart() == 0
    assert fake.calls[-1] == ["systemctl", "--user", "restart", service.UNIT_NAME]


def test_systemd_stop_disables_and_tolerates_missing_unit(managed) -> None:
    fake = managed("systemd", fail=("disable",))
    assert service.stop() == 0
    assert fake.calls == [
        ["systemctl", "--user", "disable", "--now", service.UNIT_NAME]
    ]
    _write(service.unit_path(), "x")
    assert service.stop() == 1


def test_launchd_start_writes_plist_and_bootstraps(managed, monkeypatch) -> None:
    import plistlib

    fake = managed("launchd")
    states = iter([False, True, True])
    monkeypatch.setattr(service, "_launchd_loaded", lambda: next(states))
    assert service.start() == 0
    plist = plistlib.loads(service.plist_path().read_bytes())
    assert plist["Label"] == service.LAUNCHD_LABEL
    assert plist["ProgramArguments"] == [str(managed.launcher), "client", "run"]
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["EnvironmentVariables"]["TOKENAGE_ROOT"] == "/dev/checkout"
    assert plist["StandardOutPath"] == str(service.log_path())
    domain = f"gui/{os.getuid()}"
    assert fake.calls[-1] == [
        "launchctl",
        "bootstrap",
        domain,
        str(service.plist_path()),
    ]
    assert ["launchctl", "enable", f"{domain}/{service.LAUNCHD_LABEL}"] in fake.calls


def test_launchd_stop_boots_out_and_disables(managed) -> None:
    fake = managed("launchd")
    assert service.stop() == 0
    target = f"gui/{os.getuid()}/{service.LAUNCHD_LABEL}"
    assert fake.calls == [
        ["launchctl", "bootout", target],
        ["launchctl", "disable", target],
    ]


def test_unsupported_platform_tells_the_user_to_run_it_themselves(
    managed, capsys
) -> None:
    fake = managed(None)
    assert service.start() == 1
    assert service.stop() == 1
    assert fake.calls == []
    assert "tokenage client run" in capsys.readouterr().err


def test_start_without_launcher_fails_clearly(managed, monkeypatch, capsys) -> None:
    managed("systemd")
    monkeypatch.setattr(service, "_launcher", lambda: None)
    assert service.start() == 1
    assert "launcher" in capsys.readouterr().err
    assert not service.unit_path().exists()


def test_start_failure_reports_the_command(managed, capsys) -> None:
    managed("systemd", fail=("enable",))
    assert service.start() == 1
    assert "enable --now" in capsys.readouterr().err


def test_manager_requires_a_working_systemctl_user(monkeypatch) -> None:
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    for code, expected in ((0, "systemd"), (1, None)):
        monkeypatch.setattr(
            service,
            "_run",
            lambda cmd, code=code: subprocess.CompletedProcess(cmd, code, "", ""),
        )
        assert service._manager() == expected
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    assert service._manager() is None
    monkeypatch.setattr(service.sys, "platform", "darwin")
    assert service._manager() == "launchd"


def test_status_reports_the_manager_and_last_report(managed, capsys) -> None:
    fake = managed("systemd")
    assert service.run_status(as_json=True) == 0
    assert fake.calls == [
        ["systemctl", "--user", "is-active", "--quiet", service.UNIT_NAME]
    ]
    _write_json(
        service.state_path(),
        {"last_check_at": 2, "last_report_at": 3, "last_report_status": "ok"},
    )
    managed("systemd", fail=("is-active",))
    assert service.run_status(as_json=True) == 1
    data = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert data["running"] is False
    assert data["manager"] == "systemd"
    assert data["last_report_at"] == 3
    assert data["last_report_status"] == "ok"


def test_run_foreground_daemon_writes_state_and_stops_on_sigterm(
    device_home: Path,
) -> None:
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        "TOKENAGE_HOME": str(device_home / ".tokenage"),
        "HOME": str(device_home),
        "TOKENAGE_CLIENT_COMMIT": "a" * 40,
    }
    process = subprocess.Popen(
        [sys.executable, "-P", "-m", "client", "client", "run"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not service._read_state().get(
            "last_check_at"
        ):
            time.sleep(0.05)
        assert service._read_state()["last_check_at"] is not None
        process.terminate()
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


# ------------------------------------------------------------------- reporting


class FakePost:
    def __init__(self, *, status_code: int = 204, error: Exception | None = None):
        self.calls: list[dict] = []
        self.status_code = status_code
        self.error = error

    def __call__(self, url, *, json=None, headers=None, timeout=None):
        self.calls.append(
            {"url": url, "json": json, "headers": headers, "timeout": timeout}
        )
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status_code, request=httpx.Request("POST", url))


def _signed_in(device_home: Path) -> None:
    _write_json(
        device_home / ".tokenage" / "credentials.json",
        {
            "server_url": "https://srv.example",
            "cli_token": "cli-token",
            "otlp_logs_endpoint": ENDPOINT,
        },
    )


def test_report_signed_in_posts_with_bearer(device_home: Path, monkeypatch) -> None:
    _signed_in(device_home)
    fake = FakePost()
    monkeypatch.setattr(service.httpx, "post", fake)
    state = {"last_report_at": None, "last_report_status": None}

    service._report_once(state, service.health_payload())

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["url"] == "https://srv.example/devices/status"
    assert call["headers"] == {"Authorization": "Bearer cli-token"}
    assert call["timeout"] == service.REPORT_TIMEOUT_SECONDS
    assert call["json"]["device_name"]
    assert "installation_key" not in call["json"]
    assert state["last_report_status"] == "ok"
    assert isinstance(state["last_report_at"], int)


def test_report_unsigned_client_with_local_server_makes_no_request(
    device_home: Path, monkeypatch, tmp_path
) -> None:
    server_root = tmp_path / "server"
    (server_root / ".venv" / "bin").mkdir(parents=True)
    (server_root / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    monkeypatch.setenv("TOKENAGE_ROOT", str(server_root))
    fake = FakePost()
    monkeypatch.setattr(service.httpx, "post", fake)
    state = {"last_report_at": None, "last_report_status": None}

    service._report_once(state, service.health_payload())

    assert fake.calls == []


def test_report_without_server_makes_no_request(device_home: Path, monkeypatch) -> None:
    fake = FakePost()
    monkeypatch.setattr(service.httpx, "post", fake)
    state = {"last_report_at": None, "last_report_status": None}

    service._report_once(state, service.health_payload())

    assert fake.calls == []
    assert state == {"last_report_at": None, "last_report_status": None}


@pytest.mark.parametrize(
    "fake",
    [
        FakePost(error=httpx.ConnectError("down")),
        FakePost(status_code=500),
    ],
    ids=["connection-error", "http-500"],
)
def test_report_failure_marks_state_and_the_loop_continues(
    device_home: Path, monkeypatch, fake: FakePost, caplog
) -> None:
    _signed_in(device_home)
    monkeypatch.setattr(service.httpx, "post", fake)
    state = {"last_check_at": None, "last_report_at": None, "last_report_status": None}

    service._check_once(state)

    assert state["last_report_status"] == "failed"
    assert (
        "ConnectError" if fake.error else "HTTPStatusError, status 500"
    ) in caplog.text
    assert "cli-token" not in caplog.text
    assert state["last_report_at"] is None
    assert state["last_check_at"] is not None


def test_kilo_outside_path_is_detected_and_wired(device_home: Path) -> None:
    # The background service never sources the shell rc that adds ~/.kilo/bin.
    _write(device_home / ".kilo" / "bin" / "kilo", "")

    assert setup.installed_agents() == ["kilo"]
    assert service.health_payload()["detected"]["kilo"] == {"found": True}


# ------------------------------------------------------------------- local proxy


def _record(state: dict, pid: int | None = None) -> None:
    from client.proxy import runtime

    runtime.record_proxy_state(state)
    if pid is not None:  # pretend another process wrote it
        data = service._read_state()
        data["proxy"]["pid"] = pid
        _write_json(service.state_path(), data)


RUNNING = {"state": "running", "port": 4000, "url": "http://127.0.0.1:4000"}
FAILED = {"state": "failed", "error": "port 4000 (from client.yaml) is in use"}


def test_foreground_starts_proxy_and_stops_it_on_shutdown(
    device_home: Path, monkeypatch
) -> None:
    from client import relay
    from client.proxy import runtime

    events: list[str] = []
    monkeypatch.setattr(
        relay, "start_relay", lambda: events.append("relay") or Handle()
    )
    monkeypatch.setattr(
        service,
        "_reconcile_relay",
        lambda *, stopping: events.append("fallback") if stopping else None,
    )

    class Handle:
        def stop(self) -> None:
            events.append("stop")

    monkeypatch.setattr(
        runtime, "start_proxy", lambda: events.append("start") or Handle()
    )
    handlers: dict = {}
    monkeypatch.setattr(service.signal, "signal", lambda n, h: handlers.update({n: h}))

    def check(state):
        events.append("check")
        handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr(service, "_check_once", check)
    monkeypatch.setattr(service.logging, "basicConfig", lambda **kw: None)
    assert service.run_foreground() == 0
    assert events == ["start", "relay", "check", "fallback", "stop", "stop"]


def test_service_keeps_running_when_proxy_cannot_bind(device_home: Path) -> None:
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    port = blocker.getsockname()[1]
    _write(
        device_home / ".tokenage" / "client.yaml",
        f"proxy:\n  port: {port}\n  providers: {{}}\n",
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        "TOKENAGE_HOME": str(device_home / ".tokenage"),
        "HOME": str(device_home),
        "TOKENAGE_CLIENT_COMMIT": "a" * 40,
    }
    process = subprocess.Popen(
        [sys.executable, "-P", "-m", "client", "client", "run"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not service._read_state().get(
            "last_check_at"
        ):
            time.sleep(0.05)
        state = service._read_state()
        assert state["last_check_at"] is not None  # still reporting
        assert state["proxy"]["state"] == "failed"
        assert state["proxy"]["pid"] == process.pid
        assert process.poll() is None
        process.terminate()
        assert process.wait(timeout=10) == 0
    finally:
        blocker.close()
        if process.poll() is None:
            process.kill()
            process.wait()


def test_client_status_shows_proxy_only_while_the_service_is_alive(
    managed, capsys
) -> None:
    _record(RUNNING)
    managed("systemd")
    assert service.run_status(as_json=False) == 0
    assert "  proxy       http://127.0.0.1:4000\n" in capsys.readouterr().out
    assert service.service_status()["proxy"]["url"] == RUNNING["url"]

    managed("systemd", fail=("is-active",))  # service stopped: record is stale
    assert service.service_status()["proxy"] is None

    _record(RUNNING, pid=2**22 + 12345)  # active unit, but dead writer
    managed("systemd")
    assert service.service_status()["proxy"] is None


def test_client_status_shows_failure_and_hides_disabled(managed, capsys) -> None:
    managed("systemd")
    _record(FAILED)
    service.run_status(as_json=False)
    assert (
        "  proxy       failed: port 4000 (from client.yaml) is in use"
        in capsys.readouterr().out
    )
    _record({"state": "disabled"})
    service.run_status(as_json=False)
    assert "proxy" not in capsys.readouterr().out


def test_client_start_prints_proxy_outcome(managed, capsys) -> None:
    managed("systemd")
    _record(RUNNING)
    assert service.start() == 0
    assert "  proxy     http://127.0.0.1:4000" in capsys.readouterr().out
    _record(FAILED)
    service.restart()
    assert "  proxy     failed: port 4000" in capsys.readouterr().out
    _record({"state": "disabled"})
    service.start()
    assert "  proxy " not in capsys.readouterr().out
    _record(RUNNING, pid=2**22 + 12345)  # old service's record: not shown
    service.start()
    assert "  proxy " not in capsys.readouterr().out


def test_launchd_restart_retries_bootstrap_and_checks_loaded(managed, monkeypatch):
    fake = managed("launchd")
    original = service._run
    attempts = []

    def run(cmd):
        if cmd[1] == "bootstrap":
            attempts.append(1)
            if len(attempts) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "still loaded")
        return original(cmd)

    monkeypatch.setattr(service, "_run", run)
    monkeypatch.setattr(service.time, "sleep", lambda _: None)
    assert service.restart() == 0
    assert len(attempts) == 2
    assert any(cmd[1] == "bootout" for cmd in fake.calls)


def test_launchd_restart_fails_on_bootout(managed):
    fake = managed("launchd", fail=("bootout",))
    assert service.restart() == 1
    assert any(cmd[1] == "bootstrap" for cmd in fake.calls)


def test_launchd_bootstraps_even_if_enable_fails(managed):
    fake = managed("launchd", fail=("enable",))
    assert service.restart() == 1
    assert any(cmd[1] == "bootstrap" for cmd in fake.calls)


@pytest.fixture
def push(device_home, monkeypatch):
    from types import SimpleNamespace

    from client import auto_update, update_notice

    _signed_in(device_home)
    calls = []
    clock = SimpleNamespace(
        now=100,
        installed="1.2.3",
        disk="1.2.3",
        versions={},
        result=0,
        swap=False,
        calls=calls,
    )
    monkeypatch.setenv("TOKENAGE_SUPERVISED", "1")
    monkeypatch.setattr(service, "client_root", lambda: service.PACKAGE_ROOT)
    monkeypatch.setattr(
        service.update, "installed_snapshot", lambda: (clock.disk, None)
    )
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(update_notice, "time", service.time)
    monkeypatch.setattr(service, "client_version", lambda: clock.installed)
    monkeypatch.setattr(service, "_reconcile_relay", lambda **kw: None)
    monkeypatch.setattr(service, "_refresh_providers", lambda *_: None)
    monkeypatch.setattr(service, "_run", lambda *_: pytest.fail("service manager"))
    monkeypatch.setattr(
        service.httpx,
        "post",
        lambda url, **kw: httpx.Response(
            200, json={"client": clock.versions}, request=httpx.Request("POST", url)
        ),
    )
    monkeypatch.setattr(auto_update.random, "randint", lambda low, high: 120)

    def install(*, version, from_service, service_target, on_failure):
        assert service_target == service._report_target()
        assert from_service
        assert service.update_state().last_result == "started"
        calls.append(version)
        if not clock.result or clock.swap:
            clock.disk = version
        if clock.result:
            on_failure("incompatible pinned installer")
        return clock.result

    monkeypatch.setattr(service.update, "update_client", install)
    return clock


@pytest.mark.parametrize("version", ["1.2.4", "1.10.0"])
def test_push_survives_restart_and_applies_once(push, version):
    push.versions = {"recommended": version}
    assert not service._check_once({})
    push.now += 119
    assert not service._check_once(service._read_state())
    assert push.calls == []
    push.now += 1
    assert service._check_once(service._read_state())
    assert service.update_state().last_result == "success"
    push.installed = version
    push.now += 3600
    assert not service._check_once(service._read_state())
    assert push.calls == [version]


@pytest.mark.parametrize(
    "reason", ["withdraw", "manual", "disabled", "swap_failed", "success"]
)
def test_push_after_idle_gets_fresh_jitter(push, reason):
    from client.paths import client_config_path

    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    push.now += 60
    if reason == "withdraw":
        push.versions = {}
    elif reason == "manual":
        push.installed = "1.2.4"
    elif reason == "disabled":
        client_config_path().write_text("auto_update: false")
    else:
        push.now += 60
        push.swap = True
        push.result = int(reason == "swap_failed")
        assert service._check_once(service._read_state())
        push.installed = push.disk

    assert not service._check_once(service._read_state())
    assert service.update_state().pending is None
    assert service.update_state().due_at is None
    push.now += 86400
    client_config_path().write_text("auto_update: true")
    push.versions = {"recommended": "1.2.5"}
    assert not service._check_once(service._read_state())
    assert service.update_state().due_at == push.now + 120


def test_push_replaced_while_pending_keeps_jitter(push):
    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    push.now += 60
    push.versions = {"recommended": "1.2.5"}
    assert not service._check_once(service._read_state())
    push.now += 60
    assert service._check_once(service._read_state())
    assert push.calls == ["1.2.5"]


@pytest.mark.parametrize("elapsed", [60, 3599, 86400])
def test_push_after_withdrawal_respects_failure_backoff(push, elapsed):
    push.result = 1
    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    push.now += 120
    assert not service._check_once(service._read_state())
    retry_at = push.now + 3600
    push.versions = {}
    assert not service._check_once(service._read_state())
    assert service.update_state().due_at is None
    push.now += elapsed
    push.versions = {"recommended": "1.2.5"}
    assert not service._check_once(service._read_state())
    assert service.update_state().due_at == max(push.now + 120, retry_at)
    assert push.calls == ["1.2.4"]


def test_push_retry_deadlines_and_status(push, capsys):
    from client import status

    push.result = 1
    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    push.now += 120
    for count, hours in enumerate([1, 2, 4, 8, 16, 24, 24], 1):
        assert not service._check_once(service._read_state())
        assert service.update_state().due_at == push.now + hours * 3600
        push.now += hours * 3600 - 1
        assert not service._check_once(service._read_state())
        assert len(push.calls) == count
        push.now += 1
    status.run_status(as_json=False)
    out = capsys.readouterr().out
    assert "recommended" in out and "pending 1.2.4" in out and "1.2.4 failed" in out
    assert "incompatible pinned installer" in out
    assert "tokenage update --version 1.2.4" in out

    push.versions = {}
    assert not service._check_once(service._read_state())
    status.run_status(as_json=True)
    plan = json.loads(capsys.readouterr().out)["update"]
    assert plan["last_result"] == "failed" and plan["notice"] is None
    status.run_status(as_json=False)
    assert "1.2.4 failed (incompatible pinned installer)" in capsys.readouterr().out


@pytest.mark.parametrize("field", ["server_url", "cli_token"])
def test_push_plan_belongs_to_reporting_login(push, field):
    from client import status
    from client.paths import credentials_path
    from client.update_notice import read_update

    push.versions = {"recommended": "1.2.5", "min": "1.2.4"}
    assert not service._check_once({})
    assert read_update()["min"] == "1.2.4"
    assert "cli-token" not in service.state_path().read_text()
    credentials = json.loads(credentials_path().read_text())
    credentials[field] += "-other"
    _write_json(credentials_path(), credentials)
    assert not read_update()
    assert "update" not in status.collect()
    push.now += 120
    assert not service._check_once(service._read_state())
    assert not push.calls  # The new login gets its own schedule.
    assert read_update()["due_at"] == push.now + 120


def test_push_drops_due_plan_when_login_changes_during_report(push, monkeypatch):
    from client import auth

    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    push.now += 120
    post = service.httpx.post

    def switch_login(url, **kwargs):
        auth.save_credentials(
            {"server_url": "https://other.example", "cli_token": "other"}
        )
        return post(url, **kwargs)

    monkeypatch.setattr(service.httpx, "post", switch_login)
    assert not service._check_once(service._read_state())
    assert not push.calls
    assert "update" not in service._read_state()


@pytest.mark.parametrize("reason", ["disabled", "stopped", "stale"])
def test_pending_notice_requires_active_service(push, reason):
    from client import status
    from client.paths import client_config_path
    from client.update_notice import notice, read_update

    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    assert notice(read_update(), push.installed) is None
    if reason == "disabled":
        client_config_path().write_text("auto_update: false")
    elif reason == "stopped":
        service._write_state({**service._read_state(), "update_pid": 2**22 + 12345})
    else:
        push.now += 480  # An install may still be running.
        assert notice(read_update(), push.installed) is None
        push.now += 11
    instruction = "tokenage update --version 1.2.4"
    assert instruction in notice(read_update(), push.installed)
    assert instruction in status.collect()["update"]["notice"]


@pytest.mark.parametrize(
    "target,minimum,enabled,pending,notice",
    [
        ("1.2.3", None, True, None, None),
        ("2.0.0", None, True, None, "2.0.0"),
        ("0.9.0", None, True, None, "0.9.0"),
        ("1.2.5", None, False, None, "1.2.5"),
        (None, "1.2.10", False, None, "1.2.10"),
        ("1.2.5", "1.2.4", True, "1.2.5", "1.2.5"),
        ("1.2.5", "1.2.5", True, "1.2.5", "1.2.5"),
        ("1.2.5", "1.2.4", False, None, "1.2.5"),
        ("1.1.0", None, True, None, "1.1.0"),
        ("1.2.5", None, True, "1.2.5", None),
    ],
)
def test_push_policy_and_notice(
    push, target, minimum, enabled, pending, notice, capsys, monkeypatch
):
    from client import cli, status
    from client.paths import client_config_path

    monkeypatch.setattr(cli, "client_version", lambda: push.installed)
    client_config_path().write_text(f"auto_update: {enabled}")
    push.versions = {"recommended": target, "min": minimum}
    assert not service._check_once({})
    assert service.update_state().pending == pending
    assert not push.calls
    status.run_status(as_json=False)
    out = capsys.readouterr().out
    assert ("automatic updates are off" in out) == (not enabled)
    monkeypatch.setattr(cli, "_run_subcommand", lambda *_: 0)
    assert cli.main(["setup"]) == 0
    err = capsys.readouterr().err
    for text in (out, err):
        if notice:
            assert f"{notice}, run `tokenage update --version {notice}`" in text
        else:
            assert "update available" not in text


def test_successful_push_requests_supervisor_restart(device_home, monkeypatch):
    from types import SimpleNamespace

    from client import event_spool, otlp_spool, relay, retirement
    from client.proxy import runtime

    stopped = []
    monkeypatch.setattr(
        runtime,
        "start_proxy",
        lambda: SimpleNamespace(stop=lambda: stopped.append(True)),
    )
    monkeypatch.setattr(relay, "start_relay", lambda: None)
    monkeypatch.setattr(retirement, "start_cleanup", lambda: None)
    for spool in (event_spool, otlp_spool):
        monkeypatch.setattr(
            spool, "start_drain", lambda: SimpleNamespace(set=lambda: None)
        )
    monkeypatch.setattr(service.signal, "signal", lambda *_: None)
    monkeypatch.setattr(service.logging, "basicConfig", lambda **kw: None)
    monkeypatch.setattr(service, "_check_once", lambda state: True)
    monkeypatch.setattr(service, "_run", lambda *_: pytest.fail("service manager"))
    assert service.run_foreground() == os.EX_TEMPFAIL
    assert stopped == [True]


def test_service_setup_without_relay_never_calls_manager(device_home, monkeypatch):
    from client import relay

    monkeypatch.setenv("TOKENAGE_SERVICE_UPDATE", "1")
    monkeypatch.setattr(relay, "live_port", lambda: None)
    monkeypatch.setattr(service, "_manager", lambda: pytest.fail("service manager"))
    monkeypatch.setattr(setup, "RELAY_WAIT_SECONDS", 0)
    assert setup._available_relay(start_service=True) is None


def test_invalid_reply_does_not_install_stale_target(push, monkeypatch, caplog):
    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    push.now += 120
    push.versions = {"recommended": "invalid-private-value"}
    assert not service._check_once(service._read_state())
    assert "invalid-private-value" not in caplog.text
    monkeypatch.setattr(
        service.httpx,
        "post",
        lambda url, **kw: httpx.Response(204, request=httpx.Request("POST", url)),
    )
    assert not service._check_once(service._read_state())
    assert service.update_state().pending is None
    assert push.calls == []


@pytest.mark.parametrize("mode", ["foreground", "checkout", "missing", "different"])
def test_push_requires_supervised_snapshot(push, monkeypatch, mode):
    from client.update_notice import notice, read_update

    assert "TOKENAGE_SUPERVISED=1" in service.render_unit(Path("/bin/tokenage"))
    assert (
        service.plistlib.loads(service.render_plist(Path("/bin/tokenage")))[
            "EnvironmentVariables"
        ]["TOKENAGE_SUPERVISED"]
        == "1"
    )
    if mode == "foreground":
        monkeypatch.delenv("TOKENAGE_SUPERVISED")
    elif mode == "checkout":
        monkeypatch.setenv("TOKENAGE_ROOT", "/checkout")
    else:
        monkeypatch.setattr(
            service,
            "client_root",
            lambda: None if mode == "missing" else Path("/other"),
        )
    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    assert not service.update_state().pending
    assert "tokenage update --version 1.2.4" in notice(read_update(), push.installed)


def test_push_failed_after_swap_restarts(push, caplog):
    push.versions = {"recommended": "1.2.4"}
    push.result, push.swap = 1, True
    caplog.set_level("INFO")
    assert not service._check_once({})
    push.now += 120
    assert service._check_once(service._read_state())
    assert service.update_state().last_result == "failed"
    assert "supervisor restart" in caplog.text
    assert "scheduled client update" in caplog.text
    assert "starting client update" in caplog.text


def test_push_restart_mismatch_and_flapping_back_off(push):
    push.versions = {"recommended": "1.2.4"}
    assert not service._check_once({})
    push.now += 120
    assert service._check_once(service._read_state())
    for versions in ({}, {"recommended": "1.2.6"}, {"recommended": "1.2.4"}):
        push.now += 60
        push.versions = versions
        assert not service._check_once(service._read_state())
        assert service.update_state().last_result == "failed"
        assert service.update_state().due_at == (280 + 3600 if versions else None)
    assert push.calls == ["1.2.4"]


def test_push_bad_running_version(push):
    from client.update_notice import notice, read_update

    push.installed = "bad"
    push.versions = {"recommended": "1.2.4", "min": "1.2.2"}
    assert not service._check_once({})
    assert not service.update_state().pending
    assert notice(read_update(), push.installed) is None


def test_cli_notice_is_light_and_skips_internal_commands(push, monkeypatch, capsys):
    from client import cli

    push.versions = {"recommended": "2.0.0"}
    assert not service._check_once({})
    monkeypatch.setitem(sys.modules, "client.service", None)
    monkeypatch.setattr(cli, "client_version", lambda: push.installed)
    monkeypatch.setattr(cli, "_run_subcommand", lambda *_: 0)
    monkeypatch.setattr(cli, "_run_tracking", lambda *_: 0)
    for args in (
        ["update"],
        ["setup", "--help"],
        ["client", "restart", "--if-running"],
        ["codex"],
        ["check-server"],
    ):
        assert cli.main(args) == 0
    assert not capsys.readouterr().err
    assert cli.main(["setup"]) == 0
    assert "tokenage update --version 2.0.0" in capsys.readouterr().err


def test_missing_versions_preserve_update_plan(push, monkeypatch, caplog):
    push.versions = {"recommended": "1.2.4", "min": "1.2.4"}
    assert not service._check_once({})
    plan = service._read_state()["update"]
    assert plan["due_at"] == push.now + 120
    push.now += 60
    monkeypatch.setattr(
        service.httpx,
        "post",
        lambda url, **kw: httpx.Response(
            200, json={}, request=httpx.Request("POST", url)
        ),
    )
    assert not service._check_once(service._read_state())
    assert service._read_state()["update"] == plan
    assert "invalid device status reply" not in caplog.text
