"""Sign-in and credentials.

The server is a fake httpx (interface-compatible: .get for pre-flight, .post
for the exchange); stdin is fed via monkeypatched builtins.input. Agent wiring
lives in client.setup and is exercised through the same entry point.
"""

from __future__ import annotations

import json
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from client import auth, paths, setup, track
from client import cli as client_cli
from protocol import CURRENT_GENERATION

EXCHANGE_PAYLOAD = {
    "user": {"id": "u1", "email": "a@example.com", "name": "Alice"},
    "device_name": "testhost",
    "device_id": "device-testhost",
    "cli_token": "tokenage_cli abcdef",
    "ingest_token": "tokenage_ingest abcdef",
    "otlp": {
        "endpoint": "https://api.example.com:4005",
        "logs_endpoint": "https://api.example.com:4005/v1/logs",
    },
}


@pytest.mark.parametrize(
    "command",
    [["status"], ["logout"], ["login"], ["setup"], ["update"], ["echo", "hi"]],
)
@pytest.mark.parametrize("content", ["{secret-token", "[]", "null"])
def test_corrupt_credentials_are_reported_without_a_traceback(
    command, content, capsys, monkeypatch
):
    monkeypatch.delenv("TOKENAGE_SERVER", raising=False)
    monkeypatch.setattr(setup, "installed_agents", lambda: ["codex"])
    monkeypatch.setattr(client_cli.update, "client_root", lambda: paths.tracker_home())
    path = paths.credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    assert client_cli.main(command) == (2 if command == ["login"] else 1)
    output = capsys.readouterr()
    assert "JSON object" in output.err
    assert "Traceback" not in output.err
    assert "secret-token" not in output.err
    assert path.read_text() == content


@pytest.fixture(autouse=True)
def client_home(tmp_path, monkeypatch):
    """Credentials and agent config never touch real $HOME."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / "tracker"))


@pytest.fixture(autouse=True)
def no_client_daemon(monkeypatch):
    """A successful login starts the daemon; tests must never spawn processes."""
    from client import service

    monkeypatch.setattr(service, "_manager", lambda: None)
    monkeypatch.setattr(service, "start", lambda: 0)


class FakeHttpx:
    """The two httpx calls login makes, faked. auth.httpx keeps the real module."""

    def __init__(
        self,
        *,
        exchange_status=200,
        exchange_payload=None,
        get_error=None,
        protocol_min=None,
        protocol_max=None,
    ):
        self.calls = []
        self.post_index = 0
        self.exchange_statuses = (
            list(exchange_status)
            if isinstance(exchange_status, (list, tuple))
            else [exchange_status]
        )
        self.exchange_payload = exchange_payload or EXCHANGE_PAYLOAD
        self.get_error = get_error
        self.protocol_min = CURRENT_GENERATION if protocol_min is None else protocol_min
        self.protocol_max = CURRENT_GENERATION if protocol_max is None else protocol_max

    def get(self, url, **kwargs):
        self.calls.append(("GET", url))
        if self.get_error is not None:
            raise self.get_error
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "protocol_min": self.protocol_min,
                "protocol_max": self.protocol_max,
            },
        )

    def post(self, url, json=None, **kwargs):
        self.calls.append(("POST", url, dict(json or {})))
        status = self.exchange_statuses[
            min(self.post_index, len(self.exchange_statuses) - 1)
        ]
        self.post_index += 1
        return SimpleNamespace(status_code=status, json=lambda: self.exchange_payload)


def _install_fake_httpx(monkeypatch, fake: FakeHttpx) -> None:
    monkeypatch.setattr(auth.httpx, "get", fake.get)
    monkeypatch.setattr(auth.httpx, "post", fake.post)


def _run_login(
    monkeypatch,
    *,
    inputs,
    no_browser=True,
    ssh_env=False,
    exchange_status=200,
    extra_args=(),
    agents=(),
):
    fake = FakeHttpx(exchange_status=exchange_status)
    _install_fake_httpx(monkeypatch, fake)
    monkeypatch.delenv("TOKENAGE_SERVER", raising=False)
    for key in ("SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(key, raising=False)
    if ssh_env:
        monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 1234 10.0.0.2 22")
    monkeypatch.setattr(
        setup.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in agents else None,
    )
    opened = []
    monkeypatch.setattr(auth.webbrowser, "open", lambda url: opened.append(url))

    responses = list(inputs)

    def fake_input(prompt=""):
        if not responses:
            raise EOFError
        return responses.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)

    server = "https://srv.example"
    for index, value in enumerate(extra_args):
        if value == "--server":
            server = extra_args[index + 1]

    code = auth.login(server, device_name_arg=None, no_browser=no_browser)
    return code, fake, opened


# ------------------------------------------------------------------- login


@pytest.mark.parametrize("invalid_config", [False, True])
def test_login_reports_detected_agents_that_could_not_be_wired(
    monkeypatch, capsys, invalid_config
):
    monkeypatch.setattr(
        "client.service.start", lambda: pytest.fail("failed login started service")
    )
    if invalid_config:
        path = paths.credentials_path().parent.parent / ".codex" / "config.toml"
        path.parent.mkdir()
        path.write_text("[invalid")
    code, _, _ = _run_login(monkeypatch, inputs=["the-code"], agents=["codex"])
    assert code == 1
    assert auth.load_credentials()["cli_token"] == EXCHANGE_PAYLOAD["cli_token"]
    output = capsys.readouterr()
    assert "no detected agents could be wired" in output.err
    assert "No tracked agents detected" not in output.out


def test_logout_keep_agents_does_not_echo_unsafe_stored_collector(capsys):
    auth.save_credentials(
        {
            "server_url": "https://srv.example",
            "otlp_logs_endpoint": "https://user:secret@collector.example/v1/logs?token=secret",
        }
    )
    assert auth.logout(keep_agents=True) == 0
    output = capsys.readouterr()
    assert "secret" not in output.out + output.err


def test_login_writes_credentials_0600(monkeypatch, capsys):
    code, fake, opened = _run_login(monkeypatch, inputs=["the-one-time-code"])
    assert code == 0
    assert opened == []
    # The login URL is always printed.
    captured = capsys.readouterr()
    assert "https://srv.example/auth/cli/start" in captured.out

    # Pre-flight hit /version; exchange hit /auth/cli/exchange with the
    # normalized code (uppercase, hyphens and whitespace stripped).
    assert ("GET", "https://srv.example/version") in fake.calls
    exchange_calls = [c for c in fake.calls if c[0] == "POST"]
    assert len(exchange_calls) == 1
    assert exchange_calls[0][1] == "https://srv.example/auth/cli/exchange"
    assert exchange_calls[0][2]["code"] == "THEONETIMECODE"
    assert set(exchange_calls[0][2]) == {
        "code",
        "code_verifier",
        "installation_key",
        "client_version",
    }

    path = auth.credentials_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["server_url"] == "https://srv.example"
    assert data["email"] == "a@example.com"
    assert data["device_name"] == "testhost"
    assert data["device_id"] == EXCHANGE_PAYLOAD["device_id"]
    assert data["cli_token"] == EXCHANGE_PAYLOAD["cli_token"]
    assert data["ingest_token"] == EXCHANGE_PAYLOAD["ingest_token"]
    assert data["otlp_logs_endpoint"] == EXCHANGE_PAYLOAD["otlp"]["logs_endpoint"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # Tokens are never printed to the terminal.
    assert "tokenage_cli" not in captured.out
    assert "tokenage_cli" not in captured.err
    assert "tokenage_ingest" not in captured.out
    assert "tokenage_ingest" not in captured.err


def test_login_does_not_create_client_config(monkeypatch):
    (Path.home() / ".codex").mkdir()
    code, _, _ = _run_login(monkeypatch, inputs=["the-code"], agents=["codex"])

    assert code == 0
    assert not paths.client_config_path().exists()


def test_login_without_agent_clis_does_not_create_client_config(monkeypatch):
    code, _, _ = _run_login(monkeypatch, inputs=["the-code"], agents=[])

    assert code == 0
    assert not paths.client_config_path().exists()


def test_login_retries_on_400_then_succeeds(monkeypatch, capsys):
    code, fake, _ = _run_login(
        monkeypatch,
        inputs=["bad-code", "good-code"],
        exchange_status=[400, 200],
    )
    assert code == 0
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert [p[2]["code"] for p in posts] == ["BADCODE", "GOODCODE"]
    assert "paste it again" in capsys.readouterr().err


def test_login_registers_this_installation_across_logins_and_logout(
    monkeypatch,
):
    """The installation key is stable per machine and survives logout."""
    code, first_fake, _ = _run_login(monkeypatch, inputs=["code-one"])
    assert code == 0

    key_path = paths.installation_key_path()
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    key = key_path.read_text(encoding="utf-8").strip()
    assert len(key) >= 43

    code, second_fake, _ = _run_login(monkeypatch, inputs=["code-two"])
    assert code == 0
    first_body = [c for c in first_fake.calls if c[0] == "POST"][0][2]
    second_body = [c for c in second_fake.calls if c[0] == "POST"][0][2]
    assert first_body["installation_key"] == second_body["installation_key"] == key

    assert auth.logout(keep_agents=True) == 0
    assert key_path.read_text(encoding="utf-8").strip() == key
    assert not paths.credentials_path().exists()


@pytest.mark.parametrize(
    ("stored_server", "stored_token", "send_token"),
    [
        ("https://srv.example", "previous-ingest-token", True),
        ("https://other.example", "previous-ingest-token", False),
        ("https://srv.example", None, False),
        ("https://srv.example", "", False),
    ],
)
def test_relogin_only_sends_ingest_token_to_its_server(
    monkeypatch, capsys, stored_server, stored_token, send_token
):
    wired = []
    monkeypatch.setattr(
        setup, "wire_agents", lambda **kwargs: wired.append(kwargs) or []
    )
    auth.save_credentials({"server_url": stored_server, "ingest_token": stored_token})
    code, fake, _ = _run_login(monkeypatch, inputs=["code"])
    assert code == 0
    body = [call[2] for call in fake.calls if call[0] == "POST"][0]
    assert ("ingest_token" in body) == send_token
    if send_token:
        assert body["ingest_token"] == stored_token
    # Old servers can ignore the hint and return a rotated token as before.
    assert auth.load_credentials()["ingest_token"] == EXCHANGE_PAYLOAD["ingest_token"]
    assert wired[0]["token"] == EXCHANGE_PAYLOAD["ingest_token"]
    output = capsys.readouterr()
    assert "previous-ingest-token" not in output.out + output.err


@pytest.mark.parametrize(
    "stored_token",
    ["t" * 300, "t\u00e9", "t\n", "t\x7f"],
    ids=["overlong", "non-ascii", "newline", "delete"],
)
def test_relogin_drops_an_ingest_token_the_server_would_reject(
    monkeypatch, capsys, stored_token
):
    """An invalid stored token must not make every login fail with a 422."""
    auth.save_credentials(
        {"server_url": "https://srv.example", "ingest_token": stored_token}
    )
    code, fake, _ = _run_login(monkeypatch, inputs=["code"])
    assert code == 0
    body = [call[2] for call in fake.calls if call[0] == "POST"][0]
    assert "ingest_token" not in body
    assert auth.load_credentials()["ingest_token"] == EXCHANGE_PAYLOAD["ingest_token"]
    output = capsys.readouterr()
    assert stored_token not in output.out + output.err


def test_relogin_with_kept_ingest_token_leaves_agent_settings_unchanged(monkeypatch):
    code, _, _ = _run_login(monkeypatch, inputs=["first-code"], agents=["claude"])
    assert code == 0
    settings = Path.home() / ".claude" / "settings.json"
    original = settings.read_text()

    code, fake, _ = _run_login(monkeypatch, inputs=["second-code"], agents=["claude"])
    assert code == 0
    body = [call[2] for call in fake.calls if call[0] == "POST"][0]
    assert body["ingest_token"] == EXCHANGE_PAYLOAD["ingest_token"]
    assert settings.read_text() == original


def test_explicit_login_can_replace_corrupt_previous_credentials(monkeypatch):
    path = paths.credentials_path()
    path.parent.mkdir(parents=True)
    path.write_text("{invalid-json")
    code, fake, _ = _run_login(monkeypatch, inputs=["code"])
    assert code == 0
    body = [call[2] for call in fake.calls if call[0] == "POST"][0]
    assert "ingest_token" not in body
    assert auth.load_credentials()["ingest_token"] == EXCHANGE_PAYLOAD["ingest_token"]


def test_login_regenerates_a_corrupt_installation_key(monkeypatch):
    key_path = paths.installation_key_path()
    key_path.parent.mkdir(parents=True, exist_ok=True)

    for content in ("not-a-valid-key\n", b"\xff\xfe\x00bad"):
        if isinstance(content, str):
            key_path.write_text(content, encoding="utf-8")
        else:
            key_path.write_bytes(content)

        code, fake, _ = _run_login(monkeypatch, inputs=["code"])
        assert code == 0
        body = [c for c in fake.calls if c[0] == "POST"][0][2]
        assert body["installation_key"] not in ("not-a-valid-key", content)
        assert key_path.read_text(encoding="utf-8").strip() == body["installation_key"]


def test_login_starts_the_client_daemon(monkeypatch):
    from client import service

    started = []
    monkeypatch.setattr(service, "start", lambda: started.append(True) or 0)
    code, _, _ = _run_login(monkeypatch, inputs=["the-code"])
    assert code == 0
    assert started == [True]


def test_login_daemon_failure_is_only_a_warning(monkeypatch, capsys):
    from client import service

    monkeypatch.setattr(service, "start", lambda: 1)
    code, _, _ = _run_login(monkeypatch, inputs=["the-code"])
    assert code == 0
    assert "client service did not start" in capsys.readouterr().err


def test_login_three_failures_exit_1_no_credentials(monkeypatch):
    code, fake, _ = _run_login(
        monkeypatch,
        inputs=["bad1", "bad2", "bad3"],
        exchange_status=400,
    )
    assert code == 1
    assert not auth.credentials_path().exists()
    assert len([c for c in fake.calls if c[0] == "POST"]) == 3


def test_login_empty_input_exit_1_no_credentials(monkeypatch):
    code, fake, _ = _run_login(monkeypatch, inputs=["  "])
    assert code == 1
    assert not auth.credentials_path().exists()
    assert [c for c in fake.calls if c[0] == "POST"] == []


def test_login_ssh_skips_browser_but_prints_url(monkeypatch, capsys):
    code, _, opened = _run_login(
        monkeypatch,
        inputs=["the-code"],
        no_browser=False,
        ssh_env=True,
    )
    assert code == 0
    assert opened == []  # no webbrowser.open over SSH
    assert "https://srv.example/auth/cli/start" in capsys.readouterr().out


def test_login_unreachable_server_fails_clean(monkeypatch):
    fake = FakeHttpx(get_error=httpx.ConnectError("no route"))
    _install_fake_httpx(monkeypatch, fake)
    opened = []
    monkeypatch.setattr(auth.webbrowser, "open", lambda url: opened.append(url))

    code = auth.login("https://down.example", device_name_arg=None, no_browser=True)
    assert code == 1
    assert opened == []  # pre-flight failed before any browser open
    assert not auth.credentials_path().exists()


def test_login_requires_server(monkeypatch):
    monkeypatch.delenv("TOKENAGE_SERVER", raising=False)
    assert auth.login(None, device_name_arg=None, no_browser=True) == 2


def test_login_server_from_env(monkeypatch):
    monkeypatch.setenv("TOKENAGE_SERVER", "https://env.example")
    fake = FakeHttpx(get_error=httpx.ConnectError("stop here"))
    _install_fake_httpx(monkeypatch, fake)
    auth.login(None, device_name_arg=None, no_browser=True)
    assert ("GET", "https://env.example/version") in fake.calls


def test_login_non_json_200_exits_clean(monkeypatch):
    class BadJsonHttpx(FakeHttpx):
        def post(self, url, json=None, **kwargs):
            self.calls.append(("POST", url, dict(json or {})))
            return SimpleNamespace(
                status_code=200,
                json=lambda: (_ for _ in ()).throw(ValueError("not json")),
            )

    _install_fake_httpx(monkeypatch, BadJsonHttpx())
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    monkeypatch.setattr("builtins.input", lambda prompt="": "the-code")

    code = auth.login("https://srv.example", device_name_arg=None, no_browser=True)
    assert code == 1
    assert not auth.credentials_path().exists()


@pytest.mark.parametrize(
    ("server", "expected_code"),
    [
        ("http://srv.example", 2),
        ("HTTP://srv.example", 2),
        ("http://localhost:4004", 0),
        ("http://127.0.0.1", 0),
        ("http://[::1]:4004", 0),
        ("http://localhost.attacker.example", 2),
    ],
)
def test_login_accepts_plain_http_only_for_loopback(monkeypatch, server, expected_code):
    code, _, _ = _run_login(
        monkeypatch,
        inputs=["the-code"],
        extra_args=["--server", server],
    )
    assert code == expected_code
    assert auth.credentials_path().exists() is (expected_code == 0)


@pytest.mark.parametrize("generation", [1, 99])
def test_check_server_rejects_an_incompatible_protocol(monkeypatch, capsys, generation):
    _install_fake_httpx(
        monkeypatch, FakeHttpx(protocol_min=generation, protocol_max=generation)
    )

    assert auth.check_server("https://srv.example") == 1
    assert "incompatible" in capsys.readouterr().err


# ------------------------------------------------- credentials + installation


def test_load_credentials_raises_on_corrupt_file():
    path = auth.credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        auth.load_credentials()


def test_clear_credentials_reports_whether_there_were_any():
    assert auth.clear_credentials() is False
    auth.save_credentials({"server_url": "https://srv.example"})
    assert auth.clear_credentials() is True
    assert auth.load_credentials() is None


def test_logout_removes_credentials(monkeypatch, capsys):
    auth.save_credentials(
        {
            "server_url": "https://srv.example",
            "otlp_logs_endpoint": "https://srv.example/v1/logs",
        }
    )
    # The collector is passed on, so a foreign collector is left alone.
    seen: list[str | None] = []
    monkeypatch.setattr(
        setup,
        "disable_agents",
        lambda *, expected_endpoint: (
            seen.append(expected_endpoint) or setup.DisableResult(removed=["codex"])
        ),
    )

    assert auth.logout(keep_agents=False) == 0
    assert auth.load_credentials() is None
    assert seen == ["https://srv.example/v1/logs"]
    output = capsys.readouterr()
    assert "un-wired  codex" in output.out
    assert auth.logout(keep_agents=False) == 1
    assert "Not signed in" in capsys.readouterr().err


def test_logout_purges_the_spool_after_a_failed_unlink_and_while_signed_out(
    monkeypatch, capsys
):
    from client import otlp_spool

    auth.save_credentials(
        {
            "server_url": "https://srv.example",
            "otlp_logs_endpoint": "https://srv.example/v1/logs",
        }
    )
    directory = otlp_spool.spool_dir()
    directory.mkdir(parents=True)
    stuck = directory / "stuck.json"
    stuck.write_text("{}")
    real_unlink = Path.unlink
    failing = {"on": True}

    def unlink(self, missing_ok=False):
        if failing["on"] and self == stuck:
            raise OSError("busy")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    cleaned: list[str | None] = []
    monkeypatch.setattr(
        setup,
        "disable_agents",
        lambda *, expected_endpoint: (
            cleaned.append(expected_endpoint) or setup.DisableResult()
        ),
    )

    # A stuck spool file neither aborts logout nor prevents agent cleanup.
    assert auth.logout(keep_agents=False) == 0
    assert cleaned == ["https://srv.example/v1/logs"]
    assert stuck.exists()
    assert "spooled usage" in capsys.readouterr().err

    # The leftover is retried, even now that the credentials are gone.
    failing["on"] = False
    assert auth.logout(keep_agents=False) == 1
    assert not stuck.exists()


def test_logout_keep_agents_names_the_collector_not_the_api(capsys):
    auth.save_credentials(
        {
            "server_url": "https://api.example",
            "otlp_logs_endpoint": "https://collector.example/v1/logs",
        }
    )

    assert auth.logout(keep_agents=True) == 0
    warning = capsys.readouterr().err
    assert "https://collector.example/v1/logs" in warning
    assert "https://api.example" not in warning


@pytest.mark.parametrize("keep_agents", [False, True])
@pytest.mark.parametrize("status", [204, 401, 404, 500, 503, 307])
def test_logout_revokes_before_local_delete(
    monkeypatch, capsys, caplog, keep_agents, status
):
    cli_token = "test-cli-secret-never-print"
    ingest_token = "test-ingest-secret-never-print"
    auth.save_credentials(
        {
            "server_url": "https://srv.example/",
            "device_id": "device-one",
            "cli_token": cli_token,
            "ingest_token": ingest_token,
        }
    )
    monkeypatch.setenv("TOKENAGE_SERVER", "https://other.example")
    calls = []

    def post(url, **kwargs):
        assert paths.credentials_path().exists()
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=status)

    monkeypatch.setattr(auth.httpx, "post", post)
    monkeypatch.setattr(setup, "disable_agents", lambda **kwargs: setup.DisableResult())
    assert auth.logout(keep_agents=keep_agents) == 0
    assert not paths.credentials_path().exists()
    assert calls == [
        (
            "https://srv.example/auth/devices/device-one/revoke",
            {
                "headers": {"Authorization": f"Bearer {cli_token}"},
                "timeout": auth._LOGOUT_TIMEOUT,
                "follow_redirects": False,
            },
        )
    ]
    output = capsys.readouterr()
    success = status == 204
    assert ("may still be active" in output.err) is not success
    if not success:
        assert "Settings → Devices" in output.err
    assert ("rejected the stored token" in output.err) is (status == 401)
    assert ("revoked on the server" in output.out) is success
    assert ("stays listed" in output.out) is not success
    if keep_agents:
        assert ("will be rejected" in output.err) is success
        assert ("may keep reporting" in output.err) is not success
    for token in (cli_token, ingest_token):
        assert token not in output.out + output.err + caplog.text


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
def test_logout_offline_deletes_credentials_and_warns(
    monkeypatch, capsys, caplog, error
):
    token = "test-cli-secret-never-print"
    auth.save_credentials(
        {"server_url": "https://srv.example", "device_id": "one", "cli_token": token}
    )

    def post(*args, **kwargs):
        raise error(f"sensitive error containing {token}")

    monkeypatch.setattr(auth.httpx, "post", post)
    assert auth.logout(keep_agents=True) == 0
    assert auth.load_credentials() is None
    output = capsys.readouterr()
    assert "may still be active" in output.err
    assert "Settings → Devices" in output.err
    assert "may keep reporting" in output.err
    assert "will be rejected" not in output.err
    assert token not in output.out + output.err + caplog.text


@pytest.mark.parametrize("device_id", [None, "", "..", "a/b", 7])
def test_logout_without_usable_device_id_looks_up_current_device(
    monkeypatch, capsys, caplog, device_id
):
    token = "test-cli-secret-never-print"
    credentials = {"server_url": "https://srv.example", "cli_token": token}
    if device_id is not None:
        credentials["device_id"] = device_id
    auth.save_credentials(credentials)
    calls = []

    def get(url, **kwargs):
        calls.append(("GET", url, kwargs))
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "web_sessions": [{"id": "web-1", "current": False}],
                "devices": [
                    {"id": "other", "current": False},
                    {"id": "device-current", "current": True},
                ],
            },
        )

    def post(url, **kwargs):
        calls.append(("POST", url, kwargs))
        return SimpleNamespace(status_code=204)

    monkeypatch.setattr(auth.httpx, "get", get)
    monkeypatch.setattr(auth.httpx, "post", post)
    assert auth.logout(keep_agents=True) == 0
    assert auth.load_credentials() is None
    request = {
        "headers": {"Authorization": f"Bearer {token}"},
        "timeout": auth._LOGOUT_TIMEOUT,
        "follow_redirects": False,
    }
    assert calls == [
        ("GET", "https://srv.example/auth/devices", request),
        ("POST", "https://srv.example/auth/devices/device-current/revoke", request),
    ]
    output = capsys.readouterr()
    assert "may still be active" not in output.err
    assert "will be rejected" in output.err
    assert "revoked on the server" in output.out
    assert token not in output.out + output.err + caplog.text


@pytest.mark.parametrize(
    "lookup",
    [
        SimpleNamespace(status_code=401, json=dict),
        SimpleNamespace(status_code=307, json=dict),
        SimpleNamespace(status_code=200, json=lambda: {"devices": []}),
        SimpleNamespace(status_code=200, json=lambda: ["not", "an", "object"]),
        SimpleNamespace(
            status_code=200,
            json=lambda: {
                "devices": [{"id": "a", "current": True}, {"id": "b", "current": True}]
            },
        ),
        SimpleNamespace(
            status_code=200, json=lambda: {"devices": [{"id": "../x", "current": True}]}
        ),
        SimpleNamespace(status_code=200, json=lambda: json.loads("not json")),
        httpx.ConnectError,
        httpx.ReadTimeout,
    ],
)
def test_logout_lookup_failure_warns_and_deletes(monkeypatch, capsys, caplog, lookup):
    token = "test-cli-secret-never-print"
    auth.save_credentials({"server_url": "https://srv.example", "cli_token": token})

    def get(*args, **kwargs):
        if isinstance(lookup, type):
            raise lookup(f"sensitive error containing {token}")
        return lookup

    def unexpected_post(*args, **kwargs):
        pytest.fail("no device identified, so nothing may be revoked")

    monkeypatch.setattr(auth.httpx, "get", get)
    monkeypatch.setattr(auth.httpx, "post", unexpected_post)
    assert auth.logout(keep_agents=True) == 0
    assert auth.load_credentials() is None
    output = capsys.readouterr()
    assert "may still be active" in output.err
    assert "Settings → Devices" in output.err
    assert "may keep reporting" in output.err
    assert "stays listed" in output.out
    rejected = getattr(lookup, "status_code", None) == 401
    assert ("rejected the stored token" in output.err) is rejected
    assert token not in output.out + output.err + caplog.text


def test_logout_revocation_deadline_bounds_a_hanging_server(monkeypatch, capsys):
    token = "test-cli-secret-never-print"
    auth.save_credentials(
        {"server_url": "https://srv.example", "device_id": "one", "cli_token": token}
    )
    release = threading.Event()

    def trickling_post(*args, **kwargs):
        release.wait(5)
        return SimpleNamespace(status_code=204)

    monkeypatch.setattr(auth, "_LOGOUT_DEADLINE", 0.05)
    monkeypatch.setattr(auth.httpx, "post", trickling_post)
    started = time.monotonic()
    try:
        assert auth.logout(keep_agents=True) == 0
    finally:
        release.set()
    assert time.monotonic() - started < 2
    assert auth.load_credentials() is None
    output = capsys.readouterr()
    assert "server unavailable or request timed out" in output.err
    assert "may keep reporting" in output.err
    assert "stays listed" in output.out
    assert token not in output.out + output.err


def test_logout_unexpected_revocation_error_is_unconfirmed(monkeypatch, capsys, caplog):
    token = "test-cli-secret-never-print"
    auth.save_credentials(
        {"server_url": "https://srv.example", "device_id": "one", "cli_token": token}
    )

    def post(*args, **kwargs):
        raise UnicodeEncodeError("ascii", token, 0, 1, f"contains {token}")

    monkeypatch.setattr(auth.httpx, "post", post)
    assert auth.logout(keep_agents=True) == 0
    assert auth.load_credentials() is None
    output = capsys.readouterr()
    assert "unexpected error during revocation" in output.err
    assert "may keep reporting" in output.err
    assert token not in output.out + output.err + caplog.text


@pytest.mark.parametrize(
    ("credentials", "reason"),
    [
        ({}, "lack a server URL or CLI token"),
        ({"server_url": "https://srv.example"}, "lack a server URL or CLI token"),
        (
            {"server_url": "http://srv.example", "cli_token": "t", "device_id": "d"},
            "stored server URL is invalid",
        ),
        (
            {
                "server_url": "https://srv.example",
                "cli_token": "tökén",
                "device_id": "d",
            },
            "lack a server URL or CLI token",
        ),
        (
            {
                "server_url": "https://srv.example",
                "cli_token": "t\nx",
                "device_id": "d",
            },
            "lack a server URL or CLI token",
        ),
    ],
)
def test_logout_unusable_credentials_warn_without_request(
    monkeypatch, capsys, credentials, reason
):
    auth.save_credentials(credentials)

    def unexpected(*args, **kwargs):
        pytest.fail("unusable credentials must not make a request")

    monkeypatch.setattr(auth.httpx, "get", unexpected)
    monkeypatch.setattr(auth.httpx, "post", unexpected)
    assert auth.logout(keep_agents=True) == 0
    assert auth.load_credentials() is None
    warning = capsys.readouterr().err
    assert reason in warning
    assert "may keep reporting" in warning


# --------------------------------------------------------- endpoint checking


@pytest.mark.parametrize(
    "raw",
    [
        "https://api.example.com:4005/v1/logs",
        "http://localhost:4005/v1/logs",
        "http://127.0.0.1:4001/otlp/v1/logs",
        "http://[::1]:4001/otlp/v1/logs",
    ],
)
def test_valid_logs_endpoint_accepts_https_and_loopback(raw):
    assert auth.valid_logs_endpoint(raw) is True


@pytest.mark.parametrize(
    "raw",
    [
        "http://api.example.com:4005/v1/logs",
        "https://api.example.com:4005/v1/other",
        "https://user:pw@api.example.com/v1/logs",
        "https://api.example.com/v1/logs?x=1",
        "not a url",
    ],
)
def test_valid_logs_endpoint_rejects_everything_else(raw):
    assert auth.valid_logs_endpoint(raw) is False


# ------------------------------------------------------- credentials + bearer


def test_usage_client_sends_bearer_from_credentials():
    auth.save_credentials({"server_url": "https://srv.example", "cli_token": "tok-1"})
    client = track.UsageApiClient()
    assert client.base_url == "https://srv.example"
    assert client.token == "tok-1"


def test_usage_client_without_credentials_has_no_server():
    client = track.UsageApiClient()
    assert client.token is None
    assert client.base_url is None
    with pytest.raises(track.ApiError, match="login --server"):
        client.get_high_watermark()


def test_usage_client_401_surfaces_relogin_message(monkeypatch):
    auth.save_credentials({"server_url": "https://srv.example", "cli_token": "t"})

    def fake_get(url, params=None, headers=None, timeout=None):
        request = httpx.Request("GET", url)
        response = httpx.Response(401, request=request)
        raise httpx.HTTPStatusError("unauthorized", request=request, response=response)

    monkeypatch.setattr(track.httpx, "get", fake_get)
    client = track.UsageApiClient()
    with pytest.raises(track.ApiError) as excinfo:
        client.get_high_watermark()
    assert "tokenage login" in str(excinfo.value)


# ------------------------------------------------------------------ wiring


def _fake_agents(monkeypatch, code=0):
    calls = []

    class Fake:
        def __init__(self, name):
            self.name = name

        def configure(self, target, endpoint, token):
            calls.append((self.name, target, endpoint, token))
            return code

    monkeypatch.setattr(setup.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        setup, "AGENT_MODULES", {n: Fake(n) for n in setup.AGENT_MODULES}
    )
    return calls


def test_wire_agents_configures_each_detected_agent_in_process(monkeypatch):
    calls = _fake_agents(monkeypatch)
    monkeypatch.setattr(
        setup.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None,
    )

    wired = setup.wire_agents(
        logs_endpoint="https://api.example.com:4005/v1/logs", token="ingest-secret"
    )
    assert wired == ["codex", "claude"]
    assert [(n, e, t) for n, _, e, t in calls] == [
        ("codex", "https://api.example.com:4005/v1/logs", "ingest-secret"),
        ("claude", "https://api.example.com:4005/v1/logs", "ingest-secret"),
    ]


def test_wire_agents_warns_when_an_agent_is_not_wired(monkeypatch, capsys):
    _fake_agents(monkeypatch, code=1)
    assert setup.wire_agents(logs_endpoint="https://x/v1/logs", token=None) == []
    assert "wiring codex failed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "tty,keys,expected",
    [
        (True, " \r", ["claude"]),  # uncheck Codex, keep Claude Code
        (True, " \x1b[B \r", []),
        (False, "", ["codex", "claude"]),  # no terminal: every detected agent
    ],
)
def test_login_wires_only_the_agents_picked(monkeypatch, capsys, tty, keys, expected):
    import sys

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    for name in ("TOKENAGE_YES", "TOKENAGE_NO_PROMPT", "TOKENAGE_SKIP_LOGIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    wired = []
    monkeypatch.setattr(
        setup, "wire_agents", lambda **kw: wired.append(kw["agents"]) or kw["agents"]
    )
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        pipe.send_text(keys)
        code, _, _ = _run_login(
            monkeypatch, inputs=["code"], agents=["codex", "claude", "trae"]
        )
    assert code == 0
    assert wired == [expected]
    if not expected:
        assert "No agents selected" in capsys.readouterr().out
    # A pick is remembered for setup and update; a default is not.
    assert setup.chosen_agents() == (expected if tty else None)


def test_login_picker_starts_from_the_saved_choice(monkeypatch):
    import sys

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    for name in ("TOKENAGE_YES", "TOKENAGE_NO_PROMPT", "TOKENAGE_SKIP_LOGIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    setup.save_chosen_agents(["claude"])
    wired = []
    monkeypatch.setattr(
        setup, "wire_agents", lambda **kw: wired.append(kw["agents"]) or kw["agents"]
    )
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        pipe.send_text(" \r")  # check Codex too
        code, _, _ = _run_login(
            monkeypatch, inputs=["code"], agents=["codex", "claude"]
        )
    assert code == 0
    assert wired == [["codex", "claude"]]
    assert setup.chosen_agents() == ["codex", "claude"]


@pytest.mark.parametrize("cancel", [False, True])
def test_login_keeps_default_without_freezing_later_agents(monkeypatch, capsys, cancel):
    from client import prompts, service

    started = []
    monkeypatch.setattr(service, "start", lambda: started.append(True) or 0)

    def pick(*args):
        if cancel:
            raise KeyboardInterrupt
        return args[2]

    monkeypatch.setattr(prompts, "multiselect", pick)
    monkeypatch.setattr(prompts, "interactive", lambda **kw: True)
    monkeypatch.setattr(prompts, "text", lambda *args, **kw: "code")
    monkeypatch.setattr(setup, "wire_agents", lambda **kw: kw["agents"])
    code, _, _ = _run_login(monkeypatch, inputs=["code"], agents=["codex"])
    assert code == 0
    assert started == [True]
    assert setup.chosen_agents() is None
    if cancel:
        assert "run tokenage login again to choose" in capsys.readouterr().err


def test_login_retains_absent_saved_agents_and_stops_unselected(monkeypatch):
    from client import prompts

    setup.save_chosen_agents(["claude", "kilo"])
    monkeypatch.setattr(prompts, "multiselect", lambda *a: ["codex"])
    settings = Path(setup.agent_targets()["claude"])
    setup.AGENT_MODULES["claude"].configure(
        str(settings), EXCHANGE_PAYLOAD["otlp"]["logs_endpoint"], "test"
    )
    monkeypatch.setattr(setup, "wire_agents", lambda **kw: kw["agents"])
    code, _, _ = _run_login(monkeypatch, inputs=["code"], agents=["codex", "claude"])
    assert code == 0
    assert setup.chosen_agents() == ["codex", "kilo"]
    assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in json.loads(
        settings.read_text()
    ).get("env", {})


def test_login_warns_without_changing_unsafe_client_config(monkeypatch, capsys):
    from client import prompts

    path = paths.client_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    original = "{proxy: {providers: {test: {api_key: private-value}}}}\n"
    path.write_text(original)
    monkeypatch.setattr(prompts, "multiselect", lambda *args: [])
    wired = []
    stopped = []
    monkeypatch.setattr(
        setup, "wire_agents", lambda **kw: wired.append(kw["agents"]) or kw["agents"]
    )
    monkeypatch.setattr(
        setup, "stop_untracked_agents", lambda chosen, endpoint: stopped.append(chosen)
    )
    code, _, _ = _run_login(monkeypatch, inputs=["code"], agents=["codex"])
    assert code == 0
    assert wired == [["codex"]]
    assert stopped == [["codex"]]
    assert path.read_text() == original
    output = capsys.readouterr()
    assert (
        "warning: agent choice not saved; using the persisted/default choice for wiring"
        in output.err
    )
    assert "private-value" not in output.err


@pytest.mark.parametrize("already_opted_in", [False, True])
def test_login_opts_in_after_service_start(monkeypatch, already_opted_in):
    if already_opted_in:
        marker = setup.relay_opt_in("claude")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    started = []
    monkeypatch.setattr("client.service.start", lambda: started.append(True) or 0)
    monkeypatch.setattr(
        "client.relay.live_port", lambda: paths.relay_port() if started else None
    )
    code, _, _ = _run_login(monkeypatch, inputs=["code"], agents=["claude"])
    assert code == 0
    assert setup.relay_opt_in("claude").exists()
    env = json.loads(Path(setup.agent_targets()["claude"]).read_text())["env"]
    assert env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] == paths.relay_endpoint()
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in env


def test_login_waits_once_after_start_when_running_relay_is_unavailable(
    monkeypatch, capsys
):
    from unittest.mock import Mock

    from client import relay, service

    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 30]
    monkeypatch.setattr(setup, "time", clock)
    monkeypatch.setattr(service, "service_status", lambda: {"running": True})
    probe = Mock(return_value=None)
    monkeypatch.setattr(relay, "live_port", probe)

    def start():
        probe.assert_called_once_with()
        clock.sleep.assert_not_called()
        return 0

    monkeypatch.setattr(service, "start", start)
    code, _, _ = _run_login(monkeypatch, inputs=["code"], agents=["claude"])
    assert code == 0
    clock.sleep.assert_called_once_with(0.1)
    output = capsys.readouterr()
    assert output.out.count("Waiting for the local OTLP relay") == 1
    assert output.err.count("Agents export directly") == 1
    assert setup.relay_opt_in("claude").exists()


@pytest.mark.parametrize("field", ["cli_token", "server_url"])
def test_logout_keeps_new_login_and_spool_during_revocation(monkeypatch, field):
    from client import otlp_spool

    original = {"server_url": "https://srv.example", "cli_token": "old"}
    replacement = {**original, field: "new"}
    auth.save_credentials(original)

    def revoke(credentials):
        assert credentials == original
        auth.save_credentials(replacement)
        return True

    monkeypatch.setattr(auth, "_revoke_logout_device", revoke)
    monkeypatch.setattr(
        otlp_spool, "clear_spool", lambda: pytest.fail("purged new login")
    )
    assert auth.logout(keep_agents=False) == 1
    assert auth.load_credentials() == replacement
