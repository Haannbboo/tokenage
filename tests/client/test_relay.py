import json
import socket
from http.client import HTTPConnection

import pytest
from starlette.testclient import TestClient

from client import agy_hooks, paths, relay, service, setup, status


def _group(*records):
    return {
        "resource": {
            "attributes": [
                {"key": "service.name", "value": {"stringValue": "claude-code"}}
            ]
        },
        "scopeLogs": [{"logRecords": list(records)}],
    }


def _record(*attrs, event="api_request"):
    return {
        "attributes": [{"key": "event.name", "value": {"stringValue": event}}, *attrs]
    }


def _spooled_record_count():
    return sum(
        len(scope["logRecords"])
        for path in agy_hooks.otlp_dir().glob("*.json")
        for resource in json.loads(path.read_text())["resourceLogs"]
        for scope in resource["scopeLogs"]
    )


def test_split_and_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    client = TestClient(relay.create_app(), base_url="http://127.0.0.1:19437")
    record = _record({"key": "model", "value": {"stringValue": "a" * 34000}})
    batch = {"resourceLogs": [_group(record, record)]}
    assert client.post("/v1/logs", json=batch).status_code == 503
    paths.credentials_path().write_text(
        json.dumps({"server_url": "https://example.org", "ingest_token": "test"})
    )
    assert client.post("/v1/logs", content=b"{}").status_code == 415
    assert agy_hooks.OTLP_MAX_FILES == 5000
    monkeypatch.setattr(agy_hooks, "OTLP_MAX_FILES", 2)
    directory = agy_hooks.otlp_dir()
    directory.mkdir(parents=True)
    (directory / "old.foreign.json").touch()
    assert client.post("/v1/logs", json=batch).status_code == 200
    files = list(agy_hooks.otlp_dir().glob("*.json"))
    assert len(files) == 2
    for path in files:
        assert path.stat().st_size <= agy_hooks.OTLP_MAX_BYTES
        assert (
            len(
                json.loads(path.read_text())["resourceLogs"][0]["scopeLogs"][0][
                    "logRecords"
                ]
            )
            == 1
        )
    assert client.post("/v1/logs", json=batch).status_code == 503


@pytest.fixture
def running_relay(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    monkeypatch.setattr(relay, "relay_port", lambda: 0)
    paths.credentials_path().write_text(
        json.dumps({"server_url": "https://example.org", "ingest_token": "test"})
    )
    handle = relay.start_relay()
    assert handle
    try:
        yield paths.relay_port()
    finally:
        handle.stop()


def test_exports_with_six_keep_alive_connections(running_relay):
    connections = [
        HTTPConnection(relay.HOST, running_relay, timeout=5) for _ in range(6)
    ]
    try:
        for conn in connections:
            conn.connect()
        for conn in connections:
            conn.request(
                "POST",
                "/v1/logs",
                b'{"resourceLogs":[]}',
                {"Content-Type": "application/json"},
            )
            response = conn.getresponse()
            response.read()
            assert response.status == 200
            assert not response.will_close
    finally:
        for conn in connections:
            conn.close()


def test_taken_port_retargets_and_reuses(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / ".tokenage"))
    (tmp_path / ".codex").mkdir()
    with socket.create_server(("127.0.0.1", 0)) as blocker:
        previous = blocker.getsockname()[1]
        from client.auth import save_private_object

        save_private_object(paths.relay_state_path(), {"port": previous})
        assert setup.wire_agents(
            logs_endpoint=paths.relay_endpoint(), token=None, agents=["claude", "codex"]
        ) == ["claude", "codex"]
        paths.credentials_path().parent.mkdir(exist_ok=True)
        paths.credentials_path().write_text(
            json.dumps({"server_url": "https://example.org", "ingest_token": "test"})
        )
        handle = relay.start_relay()
        assert handle
        try:
            port = paths.relay_port()
            assert port != previous and relay.live_port() == port
            assert f"running on 127.0.0.1:{port}" in status.render(status.collect())
            service._check_once({})
            states = setup.read_agent_states("https://example.org")
            for name in ("claude", "codex"):
                assert states[name]["configured_endpoint"] == paths.relay_endpoint(port)
                assert states[name]["status"] == "ready"
        finally:
            handle.stop()
    handle = relay.start_relay()
    assert handle
    try:
        assert relay.live_port() == port
    finally:
        handle.stop()


def test_host_and_route():
    client = TestClient(relay.create_app(), base_url="http://localhost:19437")
    for host in ("foreign.example:19437", "127.0.0.1:19438"):
        assert (
            client.post("/v1/logs", headers={"host": host}, json={}).status_code == 421
        )
    assert client.options("/v1/logs").status_code == 200
    assert client.post("/otlp/v1/logs", json={}).status_code == 404


def test_split_failure_leaves_no_prefix(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    monkeypatch.setattr(agy_hooks, "binding", lambda: "bound")
    monkeypatch.setattr(agy_hooks, "OTLP_MAX_RECORDS", 1)
    client = TestClient(relay.create_app(), base_url="http://localhost:19437")
    batch = {"resourceLogs": [_group(_record(), _record())]}
    write = agy_hooks._write_atomic
    writes = []

    def fail_second(path, text):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        writes.append(path)
        if len(writes) == 2:
            assert not list(agy_hooks.otlp_dir().glob("*.json"))
            raise OSError
        write(path, text)

    monkeypatch.setattr(agy_hooks, "_write_atomic", fail_second)
    assert client.post("/v1/logs", json=batch).status_code == 503
    assert not list(agy_hooks.otlp_dir().iterdir())
    assert client.post("/v1/logs", json=batch).status_code == 200
    assert len(list(agy_hooks.otlp_dir().glob("*.json"))) == 2


def test_oversized_record_does_not_drop_neighbors(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    monkeypatch.setattr(agy_hooks, "binding", lambda: "bound")
    client = TestClient(relay.create_app(), base_url="http://localhost:19437")
    big = _record({"key": "model", "value": {"stringValue": "界" * 66000}})
    batch = {"resourceLogs": [_group(_record(), big, _record())]}
    response = client.post("/v1/logs", json=batch)
    assert response.json() == {"partialSuccess": {"rejectedLogRecords": 1}}
    assert _spooled_record_count() == 2


def test_relay_start_timeout(tmp_path, monkeypatch):
    from unittest.mock import Mock, patch

    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    clock = Mock()
    clock.monotonic.side_effect = [0, 6, 29.9, 30]
    monkeypatch.setattr(relay, "time", clock)
    with (
        patch.object(socket, "create_server"),
        patch.object(relay.uvicorn, "Server") as server,
        patch.object(relay.threading, "Thread"),
    ):
        server.return_value.started = False
        assert relay.start_relay() is None
        assert clock.sleep.call_count == 2
        assert server.return_value.should_exit is True


def test_live_port_probe_timeout(monkeypatch):
    import os
    from unittest.mock import patch

    monkeypatch.setattr(
        relay, "read_object", lambda path: {"pid": os.getpid(), "port": 19438}
    )
    with patch.object(relay, "HTTPConnection") as connection:
        connection.return_value.getresponse.side_effect = TimeoutError
        assert relay.live_port() is None
        connection.assert_called_once_with(relay.HOST, 19438, timeout=2)
        connection.return_value.close.assert_called_once()


def test_retry_preferred_port_and_log_failure(tmp_path, monkeypatch, caplog):
    import errno

    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    attempts = []

    def bind(address):
        attempts.append(address)
        if len(attempts) == 1:
            raise OSError(errno.EADDRINUSE, "busy")
        raise PermissionError("private")

    monkeypatch.setattr(socket, "create_server", bind)
    assert relay.start_relay() is None
    assert attempts[:2] == [(relay.HOST, paths.DEFAULT_RELAY_PORT)] * 2
    assert "PermissionError" in caplog.text and "private" not in caplog.text


def test_large_body_and_request_limit_across_groups(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    monkeypatch.setattr(agy_hooks, "binding", lambda: "bound")
    client = TestClient(relay.create_app(), base_url="http://localhost:19437")
    groups = [_group(*[_record()] * 501) for _ in range(2)]
    groups[0]["scopeLogs"][0]["logRecords"][0] = {
        **_record(),
        "body": {"stringValue": "x" * 1_900_000},
    }
    retired = {
        "resource": {
            "attributes": [
                {"key": "service.name", "value": {"stringValue": "gemini-cli"}}
            ]
        },
        "scopeLogs": [{"logRecords": [{}] * 1000}],
    }
    response = client.post("/v1/logs", json={"resourceLogs": [retired, *groups]})
    assert response.json() == {"partialSuccess": {"rejectedLogRecords": 2}}
    assert _spooled_record_count() == 1000
    assert (
        client.post(
            "/v1/logs",
            content=b" " * 2_000_001,
            headers={"content-type": "application/json"},
        ).status_code
        == 413
    )


def test_unused_events_are_accepted_without_spooling_or_using_limit(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    monkeypatch.setattr(agy_hooks, "binding", lambda: "bound")
    monkeypatch.setattr(relay, "DEFAULT_MAX_RECORDS_PER_REQUEST", 1)
    client = TestClient(relay.create_app(), base_url="http://localhost:19437")
    records = [{}, _record(event="codex.tool_result"), _record(event="unused")]
    valid = _record(
        {"key": "effort", "value": {"stringValue": "custom"}},
    )
    valid.update(timeUnixNano=float("nan"), observedTimeUnixNano=float("inf"))
    batch = {"resourceLogs": [_group(*records, valid, *records)]}
    response = client.post(
        "/v1/logs",
        content=json.dumps(batch),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json() == {}
    assert _spooled_record_count() == 1
    (path,) = agy_hooks.otlp_dir().glob("*.json")
    saved = json.loads(path.read_text())["resourceLogs"][0]["scopeLogs"][0][
        "logRecords"
    ][0]
    assert saved["attributes"] == _record()["attributes"]
    assert saved["timeUnixNano"] == saved["observedTimeUnixNano"] == "0"


def test_mcode_nonfinite_count_rejects_only_completion_then_accepts_resend(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    monkeypatch.setattr(agy_hooks, "binding", lambda: "bound")
    client = TestClient(relay.create_app(), base_url="http://localhost:19437")
    count = {"key": "input_tokens", "value": {"doubleValue": float("inf")}}
    completion = _record(
        count,
        {"key": "output_tokens", "value": {"intValue": 4}},
        event="mcode.message_completed",
    )
    group = _group(_record(event="mcode.tool_decision"), completion)
    group["resource"]["attributes"][0]["value"]["stringValue"] = "mcode"
    batch = {"resourceLogs": [group]}
    response = client.post(
        "/v1/logs",
        content=json.dumps(batch),
        headers={"content-type": "application/json"},
    )
    assert response.json() == {"partialSuccess": {"rejectedLogRecords": 1}}
    assert _spooled_record_count() == 1
    count["value"] = {"intValue": 101}
    group["scopeLogs"][0]["logRecords"] = [completion]
    assert client.post("/v1/logs", json=batch).json() == {}
    assert _spooled_record_count() == 2
