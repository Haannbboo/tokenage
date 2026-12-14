import json
import socket
import threading
import time
from http.client import HTTPConnection

import pytest
from starlette.testclient import TestClient

from client import agy_hooks, paths, relay, service, setup, status


def test_split_and_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    client = TestClient(relay.create_app(), base_url="http://127.0.0.1:19437")
    record = {"attributes": [{"key": "model", "value": {"stringValue": "a" * 34000}}]}
    batch = {"resourceLogs": [{"scopeLogs": [{"logRecords": [record, record]}]}]}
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


def test_export_parses_one_body_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    active = peak = 0
    guard = threading.Lock()
    real_loads = relay.json.loads

    def slow_loads(data, *args, **kwargs):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return real_loads(data, *args, **kwargs)

    monkeypatch.setattr(relay.json, "loads", slow_loads)
    body = bytearray(b'{"resourceLogs": []}')
    threads = [
        threading.Thread(target=relay._export, args=(body, {}, "bound"))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak == 1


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


def test_concurrent_exports_queue_after_four_bodies(running_relay, monkeypatch):
    active = peak = 0
    guard = threading.Lock()
    export = relay._export

    def slow_export(*args):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.1)
            return export(*args)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(relay, "_export", slow_export)
    connections = [
        HTTPConnection(relay.HOST, running_relay, timeout=5) for _ in range(6)
    ]
    try:
        for conn in connections:
            conn.request(
                "POST", "/v1/logs", b"{}", {"Content-Type": "application/json"}
            )
        for conn in connections:
            response = conn.getresponse()
            response.read()
            assert response.status == 200
        assert peak == 4
    finally:
        for conn in connections:
            conn.close()


def test_stalled_body_times_out_and_releases_slot(running_relay, monkeypatch):
    monkeypatch.setattr(relay, "BODY_TIMEOUT", 0.05)
    headers = {"Content-Type": "application/json"}
    # Exhaust all four slots if any timeout path consistently leaks its slot.
    for _ in range(4):
        conn = HTTPConnection(relay.HOST, running_relay, timeout=5)
        try:
            conn.request("POST", "/v1/logs", b"{", {**headers, "Content-Length": "2"})
            assert conn.getresponse().status == 408
        finally:
            conn.close()
    conn = HTTPConnection(relay.HOST, running_relay, timeout=5)
    try:
        conn.request("POST", "/v1/logs", b"{}", headers)
        assert conn.getresponse().status == 200
    finally:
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
            assert port != previous and relay.answers(port)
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
        assert paths.relay_port() == port and relay.answers(port)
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
    batch = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{}, {}]}]}]}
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
    big = {"attributes": [{"key": "model", "value": {"stringValue": "界" * 66000}}]}
    batch = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{}, big, {}]}]}]}
    response = client.post("/v1/logs", json=batch)
    assert response.json() == {"partialSuccess": {"rejectedLogRecords": 1}}
    assert (
        sum(
            len(
                json.loads(p.read_text())["resourceLogs"][0]["scopeLogs"][0][
                    "logRecords"
                ]
            )
            for p in agy_hooks.otlp_dir().glob("*.json")
        )
        == 2
    )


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
    groups = [{"scopeLogs": [{"logRecords": [{}] * 501}]} for _ in range(2)]
    groups[0]["scopeLogs"][0]["logRecords"][0] = {
        "body": {"stringValue": "x" * 2_000_001}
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
    assert (
        sum(
            len(
                json.loads(p.read_text())["resourceLogs"][0]["scopeLogs"][0][
                    "logRecords"
                ]
            )
            for p in agy_hooks.otlp_dir().glob("*.json")
        )
        == 1000
    )
    assert (
        client.post(
            "/v1/logs",
            content=b" " * 16_000_001,
            headers={"content-type": "application/json"},
        ).status_code
        == 413
    )
