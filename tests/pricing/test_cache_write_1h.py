"""One-hour cache writes are a subset of all cache writes."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from tests.conftest import drain
from tests.test_otlp import _numeric_otlp_body


def test_opus_56_cache_writes():
    from src.pricing.costs import compute_input_split
    from src.pricing.models import ModelCost

    def write(total, hourly, rate=8):
        return compute_input_split(
            prompt_tokens=0,
            cached_tokens=0,
            cache_creation_tokens=total,
            cache_creation_1h_tokens=hourly,
            cost=ModelCost(4, 20, 0.4, 5, cache_write_1h=rate),
        )["cache_write_cost_usd"]

    assert write(100857, 100857) == Decimal("0.806856")
    assert write(10, 4) == Decimal("0.000062")
    assert write(10, None) == write(10, 4, None) == Decimal("0.00005")
    assert write(10, 4, 0) == Decimal("0.00003")


def test_source_rates_and_override():
    from src.pricing.costs import resolve_token_rates
    from src.pricing.maps import _parse_model_cost
    from src.pricing.models import resolve_effective_cost
    from src.pricing.snapshots import parse_rates, serialize_rates
    from src.pricing.sources import litellm, openrouter

    _, cost = litellm._parse_model_entry(
        "test-model",
        {
            "input_cost_per_token": 4e-6,
            "cache_creation_input_token_cost": 5e-6,
            "cache_creation_input_token_cost_above_1hr": 8e-6,
            "cache_creation_input_token_cost_above_200k_tokens": 10e-6,
            "cache_creation_input_token_cost_above_1hr_above_200k_tokens": 16e-6,
        },
    )
    assert parse_rates(serialize_rates(cost)) == cost
    assert cost.cache_write_1h == 8
    assert resolve_token_rates(cost, 210000)[0].cache_write_1h == 16
    override = _parse_model_cost({"cost": {"cacheWrite": 7}}, cost)
    rates, _ = resolve_token_rates(override, 210000)
    assert (rates.cache_write, rates.cache_write_1h) == (7, None)

    _, cost = openrouter._parse_model_entry(
        {
            "id": "test-model",
            "pricing": {
                "prompt": "0.000004",
                "input_cache_write_1h": "0.000008",
                "overrides": [
                    {"min_prompt_tokens": 200000, "input_cache_write_1h": "0.000016"},
                    {
                        "utc_start": "0000",
                        "utc_end": "0100",
                        "prompt": "0.000003",
                        "input_cache_write_1h": "0.000006",
                    },
                ],
            },
        }
    )
    assert cost.cache_write_1h == 8
    assert resolve_token_rates(cost, 210000)[0].cache_write_1h == 16
    assert resolve_effective_cost(cost, 0).cache_write_1h == 6


def test_old_snapshot_hash():
    from src.pricing.snapshots import parse_rates, rates_hash, serialize_rates

    old = (
        '{"cache_read":0,"cache_write":5,"input":4,"output":20,"tiers":['
        '{"cache_read":0,"cache_write":5,"input":4,"max_tokens":null,"min_tokens":0,"output":20}]}'
    )
    assert rates_hash(serialize_rates(parse_rates(old))) == rates_hash(old)


@pytest.mark.parametrize("proxy_first", [True, False])
@pytest.mark.parametrize("detail_source", ["proxy", "otlp"])
def test_merge_and_recalculate(
    api_module, fresh_db, monkeypatch, proxy_first, detail_source
):
    from src.auth.tokens import mint_token
    from src.database.models import SessionRecord, Usage, UsageHourly
    from src.database.usage import recalculate_usage_cost
    from src.pricing.maps import MODEL_COSTS
    from src.pricing.models import ModelCost

    monkeypatch.setitem(
        MODEL_COSTS, "test-model", ModelCost(0, 0, 0, 5, cache_write_1h=8)
    )
    token, user = mint_token(
        "cache@example.com", kind="ingest", db_path=fresh_db.db_path
    )
    client = TestClient(api_module.app, headers={"x-tokenage-token": token})
    proxy = dict(
        ts=1800000000000000,
        provider="upstream",
        model="test-model",
        endpoint="/v1/messages",
        client_source="claude",
        prompt_tokens=100,
        completion_tokens=40,
        cached_tokens=20,
        cache_creation_tokens=10,
        total_tokens=150,
        status=200,
    )
    detail = {"cache_creation_1h_tokens": 12}
    if detail_source == "proxy":
        proxy.update(detail)
    otlp = _numeric_otlp_body("claude", **(detail if detail_source == "otlp" else {}))
    requests = [("/ingest/v1/usage", proxy), ("/otlp/v1/logs", otlp)]
    for path, body in requests if proxy_first else reversed(requests):
        assert client.post(path, json=body).is_success
        drain()
    expected = Decimal("0.00008")
    with Session(fresh_db.database_module.get_engine(fresh_db.db_path)) as db:
        row = db.scalars(select(Usage)).one()
        assert (
            row.cache_creation_1h_tokens,
            row.cache_creation_tokens,
            row.total_tokens,
        ) == (10, 10, 150)
        assert row.total_cost_usd == expected
        for table in (UsageHourly, SessionRecord):
            assert db.scalars(select(table)).one().total_cost_usd == expected
        usage_id = row.id
    monkeypatch.setattr(api_module, "_request_user_id", lambda _: user.id)
    (logged,) = TestClient(api_module.app).get("/usage").json()
    assert logged["cache_write_cost_usd"] == float(expected)
    assert "cache_creation_1h_tokens" not in logged
    result = recalculate_usage_cost(usage_id, user_id=user.id, db_path=fresh_db.db_path)
    assert (
        result.new_costs["total_cost_usd"]
        == result.new_costs["cache_write_cost_usd"]
        == expected
    )


def test_migrate_cache_creation_1h_twice(fresh_db):
    engine = fresh_db.database_module.get_engine(fresh_db.db_path)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE usage DROP COLUMN cache_creation_1h_tokens"))
    migrate = fresh_db.schema_migrations_module.migrate_database
    assert "usage.cache_creation_1h_tokens" in migrate(fresh_db.db_path)
    column = next(
        c
        for c in inspect(engine).get_columns("usage")
        if c["name"] == "cache_creation_1h_tokens"
    )
    assert column["nullable"] and column["default"] is None
    assert migrate(fresh_db.db_path) == []
