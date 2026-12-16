"""Native agent exports must reach the same server queue with or without a relay."""

import json

import pytest
from starlette.testclient import TestClient

from client import agy_hooks, relay
from client.paths import credentials_path
from protocol.otlp import prepare_group, sanitize_record
from protocol.provider import HOST_HEADER, PROVIDER_HEADER
from tests.test_otlp import _attrs, _authed_client
from tests.test_otlp_provider import claude_record, codex_record


@pytest.mark.parametrize("service", ["claude-code", "codex_cli_rs"])
@pytest.mark.parametrize("host", ["gateway.example.com", "10.0.0.1"])
def test_relay_queue_parity(
    host, service, otlp_module, fresh_db, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
    credentials_path().write_text(
        json.dumps({"server_url": "https://example.org", "ingest_token": "test"})
    )
    resource = {
        "service.name": service,
        "session.id": "session",
        "user.email": "private",
        "user.account_uuid": "private",
    }
    headers = {PROVIDER_HEADER: "custom", HOST_HEADER: host}
    if service == "claude-code":
        resource.update(
            {"tokenage.provider": "anthropic", "anthropic.custom_base_url": "false"}
        )
        if host == "10.0.0.1":
            resource.update(
                {"tokenage.provider": "custom", "tokenage.base_url_host": host}
            )
        record = claude_record(effort="high")
    else:
        record = codex_record(model_reasoning_effort="high")
    record.update(
        body={"stringValue": "private"}, observedTimeUnixNano="1800000000000000001"
    )
    record["attributes"].extend(
        _attrs(
            {
                key: "private"
                for key in (
                    "arguments",
                    "output",
                    "prompt",
                    "user.email",
                    "account.id",
                    "extra",
                )
            }
        )
    )
    record["attributes"].append(
        {"key": "model", "value": {"arrayValue": {"values": ["private"]}}}
    )
    event = "api_request" if service == "claude-code" else "codex.api_request"
    records = [
        record,
        {},
        {"attributes": _attrs({"event.name": "unused"})},
        {
            "timeUnixNano": "1.0",
            "attributes": _attrs({"event.name": event, "tokenage.provider": "openai"}),
        },
        {
            "attributes": _attrs(
                {"event.name": event, "tokenage.provider": "invalid provider"}
            )
        },
    ]
    body = {
        "resourceLogs": [
            {
                "resource": {"attributes": _attrs(resource)},
                "scopeLogs": [{"scope": {"name": "private"}, "logRecords": records}],
            }
        ]
    }
    queue = []
    monkeypatch.setattr(
        otlp_module, "publish", lambda user, entries: queue.extend(entries)
    )
    server = _authed_client(otlp_module, fresh_db)
    assert server.post("/v1/logs", json=body, headers=headers).status_code == 200
    direct = list(queue)
    assert len(direct) == 3
    queue.clear()
    assert (
        TestClient(relay.create_app(), base_url="http://localhost:19437")
        .post("/v1/logs", json=body, headers=headers)
        .status_code
        == 200
    )
    (path,) = agy_hooks.otlp_dir().glob("*.json")
    payload = path.read_text()
    assert "private" not in payload
    (group,) = json.loads(payload)["resourceLogs"]
    assert {a["key"] for a in group["resource"]["attributes"]} == {
        "service.name",
        "session.id",
    }
    clean, *_ = group["scopeLogs"][0]["logRecords"]
    assert set(clean) == {"timeUnixNano", "observedTimeUnixNano", "attributes"}
    if host == "10.0.0.1":
        assert host not in payload
        assert _attrs({"tokenage.provider": "local"})[0] in clean["attributes"]
    elif service == "codex_cli_rs":
        assert (
            _attrs(
                {
                    "tokenage.provider": "custom",
                    "tokenage.base_url_host": "gateway.example.com",
                }
            )
            == clean["attributes"][-2:]
        )
    else:
        assert "gateway.example.com" not in payload
    assert server.post("/v1/logs", json=json.loads(payload)).status_code == 200
    assert queue == direct


@pytest.mark.parametrize("relayed", [False, True])
@pytest.mark.parametrize("source,expected", [("traex", "traex"), ("claude", "codex")])
def test_codex_source(
    source, expected, relayed, otlp_module, fresh_db, tmp_path, monkeypatch
):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from src.database.models import ToolCall, Usage
    from tests.conftest import drain

    headers = {"x-tokenage-source": source}
    tool = {"conversation.id": "conv-1", "call_id": "call", "tool_name": "read"}
    records = [
        {"attributes": _attrs({"event.name": "codex.tool_decision", **tool})},
        codex_record(),
        {
            "attributes": _attrs(
                {"event.name": "codex.tool_result", **tool, "duration_ms": 42}
            )
        },
    ]
    body = {
        "resourceLogs": [
            {
                "resource": {"attributes": _attrs({"service.name": "codex_cli_rs"})},
                "scopeLogs": [{"logRecords": records}],
            }
        ]
    }
    if relayed:
        monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path))
        credentials_path().write_text(
            json.dumps({"server_url": "https://example.org", "ingest_token": "test"})
        )
        local = TestClient(relay.create_app(), base_url="http://localhost:19437")
        assert local.post("/v1/logs", json=body, headers=headers).status_code == 200
        (path,) = agy_hooks.otlp_dir().glob("*.json")
        body = json.loads(path.read_text())
        headers = {}
    server = _authed_client(otlp_module, fresh_db)
    assert server.post("/v1/logs", json=body, headers=headers).status_code == 200
    drain()
    with Session(fresh_db.database_module.get_engine()) as db:
        usage = db.scalars(select(Usage)).one()
        call = db.scalars(select(ToolCall)).one()
        assert usage.client_source == call.client_source == expected
        assert usage.provider == ("traex" if expected == "traex" else "openai")
        assert call.duration_ms == 42


@pytest.mark.parametrize(
    "value", [0, 123, "1", "9" * 20, "", "9" * 21, "１", "-1", True, None, [], {}, 1.5]
)
def test_record_timestamps(value):
    record = sanitize_record({"timeUnixNano": value, "observedTimeUnixNano": value})
    expected = value if value in (0, 123, "1", "9" * 20) else "0"
    assert record["timeUnixNano"] == record["observedTimeUnixNano"] == expected


@pytest.mark.parametrize(
    "session", ["a_B.:9-", "a" * 256, "a" * 257, "bad id", "id\n", 123, ["id"]]
)
def test_resource_session_id(session):
    attrs = [{"key": "session.id", "value": {"stringValue": session}}]
    _, actual, _ = prepare_group({"resource": {"attributes": attrs}}, [])
    assert actual == (session if session in ("a_B.:9-", "a" * 256) else "")
