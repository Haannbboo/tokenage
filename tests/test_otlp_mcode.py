import json
import logging
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import drain
from tests.test_otlp import _attrs, _authed_client

SESSION = "mvs_0f1e2d3c"


def mcode_record(event_name="mcode.message_completed", **attributes):
    return {
        "timeUnixNano": str(1_796_585_618_822 * 1_000_000),
        "attributes": _attrs(
            {"event.name": event_name, "session.id": SESSION, **attributes}
        ),
    }


def post_logs(client, *records):
    response = client.post(
        "/v1/logs",
        json={
            "resourceLogs": [
                {
                    "resource": {"attributes": _attrs({"service.name": "mcode"})},
                    "scopeLogs": [{"logRecords": records}],
                }
            ]
        },
    )
    assert response.status_code == 200
    drain()


def hook_payload():
    """What the client hook spools for one ledger row with one tool call."""
    from client.mcode_hooks import _payload, _row_records

    row = (
        7,
        SESSION,
        "turn_1",
        "custom_provider:openrouter/minimax/minimax-m4",
        1_796_585_618_822,
    )
    tool = {"call_id": "c" * 32, "tool_name": "read", "ts_ms": 1, "duration_ms": 42}
    counts = (101, 40, 0, 10, 4)  # input, output, reasoning, cache read, write
    return json.loads(_payload(_row_records((*row, *counts), "a" * 16, [tool], 0)))


def test_mcode_hook_payload_records_usage_and_tools(otlp_module, fresh_db, monkeypatch):
    from src.database.models import ToolCall, Usage
    from src.pricing.maps import MODEL_COSTS
    from src.pricing.models import ModelCost

    monkeypatch.setitem(
        MODEL_COSTS,
        "minimax/minimax-m4",
        ModelCost(input=2, output=8, cache_read=0.5, cache_write=4),
    )
    client = _authed_client(otlp_module, fresh_db)
    for _ in range(2):  # Redelivered spool files are one request.
        assert client.post("/v1/logs", json=hook_payload()).status_code == 200
        drain()

    with Session(fresh_db.database_module.get_engine()) as db:
        usage = db.scalars(select(Usage)).one()
        tool = db.scalars(select(ToolCall)).one()
    assert (usage.client_source, usage.provider, usage.endpoint) == (
        "mcode",
        "openrouter",
        "otlp",
    )
    assert (usage.model, usage.session_id) == ("minimax/minimax-m4", SESSION)
    assert usage.ts == 1_796_585_618_822_000
    assert (usage.prompt_tokens, usage.cached_tokens) == (111, 10)
    assert (usage.completion_tokens, usage.cache_creation_tokens) == (40, 4)
    assert usage.total_tokens == 155
    assert (usage.latency_ms, usage.ttft_ms, usage.status) == (None, None, 200)
    # 101 uncached input, 10 cache reads, 4 cache writes, 40 output.
    assert usage.total_cost_usd == Decimal("0.000543")
    assert (tool.usage_id, tool.tool_name, tool.duration_ms) == (
        usage.id,
        "read",
        42,
    )
    assert tool.tool_use_id.startswith("mcode:")


def test_mcode_dedup_is_by_row_id_not_token_shape(otlp_module, fresh_db):
    from src.database.models import Usage

    client = _authed_client(otlp_module, fresh_db)
    counts = {"model": "MiniMax-M3.1-Flash", "input_tokens": 5, "output_tokens": 1}
    post_logs(
        client,
        mcode_record(**counts, **{"message.id": "store:1"}),
        mcode_record(**counts, **{"message.id": "store:2"}),
        mcode_record(**counts, **{"message.id": "store:1"}),
    )
    with Session(fresh_db.database_module.get_engine()) as db:
        rows = db.scalars(select(Usage)).all()
    assert len(rows) == 2
    # Managed login sends provider "minimax"; nothing sent falls back to it too.
    assert {(row.provider, row.model) for row in rows} == {
        ("minimax", "minimax-m3.1-flash")
    }


@pytest.mark.parametrize(
    ("attributes", "recorded"),
    [
        ({"model": "MiniMax-M3"}, True),
        ({}, False),  # NULL model in the ledger: never priced by guess.
        ({"model": "with space"}, False),
        ({"model": "MiniMax-M3", "message.id": ""}, False),
    ],
)
def test_mcode_needs_a_model_and_a_row_id(otlp_module, fresh_db, attributes, recorded):
    from src.database.models import Usage

    client = _authed_client(otlp_module, fresh_db)
    post_logs(
        client,
        mcode_record(**{"message.id": "store:1", "input_tokens": 5, **attributes}),
    )
    with Session(fresh_db.database_module.get_engine()) as db:
        assert len(db.scalars(select(Usage)).all()) == int(recorded)


def test_mcode_custom_provider_is_recorded_as_custom(otlp_module, fresh_db):
    from src.database.models import Usage

    client = _authed_client(otlp_module, fresh_db)
    post_logs(
        client,
        mcode_record(
            model="gpt-5",
            provider="custom",
            input_tokens=5,
            output_tokens=1,
            **{"message.id": "store:1"},
        ),
    )
    with Session(fresh_db.database_module.get_engine()) as db:
        usage = db.scalars(select(Usage)).one()
    # "custom" is a valid provider: not the "minimax" fallback.
    assert usage.provider == "custom"


def test_mcode_queue_keeps_only_valid_usage_metadata(otlp_module):
    record = mcode_record(
        model="minimax/minimax-m4",
        provider="Not A Provider",
        tool_name="bad name",
        prompt="secret prompt",
        input_tokens=3,
        **{"message.id": "store:1"},
    )
    attributes = otlp_module._queue_record(record, "mcode")["attributes"]
    keys = {attribute["key"] for attribute in attributes}
    assert keys == {"event.name", "session.id", "model", "input_tokens", "message.id"}


@pytest.mark.parametrize(
    "value",
    [
        {"intValue": "abc"},
        {"intValue": "-1"},
        {"stringValue": "5"},
        {},
        {"doubleValue": float("inf")},
    ],
)
def test_mcode_a_malformed_token_count_drops_the_completion(
    otlp_module, fresh_db, value
):
    from src.database.models import ToolCall, Usage

    payload = hook_payload()
    records = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    (count,) = [
        a for a in records[-1]["attributes"] if a["key"] == "input_tokens"
    ]  # The completion comes after its tool.
    count["value"] = value
    client = _authed_client(otlp_module, fresh_db)
    response = client.post(
        "/v1/logs",
        content=json.dumps(payload),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json() == {"partialSuccess": {"rejectedLogRecords": 1}}
    drain()
    with Session(fresh_db.database_module.get_engine()) as db:
        assert db.scalars(select(Usage)).all() == []
        assert db.scalars(select(ToolCall)).all() == []
    # Not stored as a zero: a well-formed resend is still recorded.
    assert client.post("/v1/logs", json=hook_payload()).status_code == 200
    drain()
    with Session(fresh_db.database_module.get_engine()) as db:
        assert db.scalars(select(Usage)).one().prompt_tokens == 111


def test_a_dropped_mcode_completion_logs_only_the_attribute_key(
    otlp_module, fresh_db, caplog
):
    from src.database.models import Usage

    payload = hook_payload()
    records = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    (count,) = [a for a in records[-1]["attributes"] if a["key"] == "input_tokens"]
    count["value"] = {"intValue": "SECRET-COUNT"}
    client = _authed_client(otlp_module, fresh_db)
    with caplog.at_level(logging.WARNING, logger="src.otlp"):
        assert client.post("/v1/logs", json=payload).status_code == 200
    drain()
    with Session(fresh_db.database_module.get_engine()) as db:
        assert db.scalars(select(Usage)).all() == []
    # Reported, not hidden — and never the value, tokens or content.
    (dropped,) = [
        record
        for record in caplog.records
        if "malformed token count" in record.getMessage()
    ]
    assert dropped.name == "src.otlp"
    assert dropped.levelno == logging.WARNING
    assert "input_tokens" in dropped.getMessage()
    assert "SECRET-COUNT" not in caplog.text
