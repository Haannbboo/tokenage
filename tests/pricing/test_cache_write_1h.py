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
            "cache_creation_input_token_cost_above_1hr_above_256k_tokens": 20e-6,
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
        cache_creation_1h_tokens=-1,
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
    assert logged["cache_creation_1h_tokens"] == 10
    assert logged["pricing"]["cache_write_1h"] == 8
    result = recalculate_usage_cost(usage_id, user_id=user.id, db_path=fresh_db.db_path)
    assert result.pricing["cache_write_1h"] == 8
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


def test_write_inheritance_and_mismatched_hourly_threshold():
    from src.pricing.costs import resolve_token_rates
    from src.pricing.maps import _parse_model_cost
    from src.pricing.models import ModelCost, ModelTier
    from src.pricing.snapshots import parse_rates, serialize_rates
    from src.pricing.sources import litellm, openrouter

    entry = {
        "input_cost_per_token": 4e-6,
        "cache_creation_input_token_cost": 5e-6,
        "cache_creation_input_token_cost_above_1hr": 8e-6,
        "input_cost_per_token_above_128k_tokens": 6e-6,
        "cache_creation_input_token_cost_above_1hr_above_200k_tokens": 16e-6,
    }
    _, stepped = litellm._parse_model_entry("test-model", entry)
    high, _ = resolve_token_rates(stepped, 210000)
    assert (high.input, high.cache_write_1h) == (6, 8)
    entry["cache_creation_input_token_cost_above_128k_tokens"] = 10e-6
    _, stepped = litellm._parse_model_entry("test-model", entry)
    entry["tiered_pricing"] = [{"range": [0], "cache_creation_input_token_cost": 10e-6}]
    _, tiered = litellm._parse_model_entry("test-model", entry)
    _, router = openrouter._parse_model_entry(
        {
            "id": "test-model",
            "pricing": {
                "prompt": "0.000004",
                "input_cache_write": "0.000005",
                "input_cache_write_1h": "0.000008",
                "overrides": [
                    {"min_prompt_tokens": 128000, "input_cache_write": "0.000010"},
                    {
                        "utc_start": "0000",
                        "utc_end": "0100",
                        "prompt": "0.000003",
                        "input_cache_write": "0.000010",
                    },
                ],
            },
        }
    )
    base = ModelCost(
        4, 0, 0, 5, cache_write_1h=8, tiers=(ModelTier(0, None, 4, 0, 0, 10),)
    )
    yaml = _parse_model_cost(
        {"cost": {"tiers": [{"range": [0], "cacheWrite": 10, "cacheWrite1h": None}]}},
        base,
    )
    for cost in (base, yaml, stepped, tiered, router, router.time_rates[0].cost):
        rates, _ = resolve_token_rates(parse_rates(serialize_rates(cost)), 210000)
        assert (rates.cache_write, rates.cache_write_1h) == (10, None)


def test_yaml_null_hourly_is_omitted():
    from src.pricing.maps import _parse_model_cost
    from src.pricing.models import ModelCost, ModelTier

    base = ModelCost(
        4, 0, 0, 5, cache_write_1h=8, tiers=(ModelTier(0, None, 4, 0, 0, 10, 16),)
    )
    assert _parse_model_cost({"cost": {"cacheWrite1h": None}}, base) == base
    assert (
        _parse_model_cost({"cost": {"cacheWrite1h": 12}}, base).tiers[0].cache_write_1h
        == 12
    )
    assert _parse_model_cost(
        {"cost": {"tiers": [{"range": [0], "cacheWrite1h": None}]}}, base
    ) == _parse_model_cost({"cost": {"tiers": [{"range": [0]}]}}, base)


def test_postgres_snapshot_failure_during_merge(api_module, fresh_db, monkeypatch):
    from src.auth.tokens import mint_token
    from src.database.models import SessionRecord, Usage, UsageHourly
    from src.pricing import snapshots
    from src.pricing.maps import MODEL_COSTS
    from src.pricing.models import ModelCost

    engine = fresh_db.database_module.get_engine(fresh_db.db_path)
    if engine.dialect.name != "postgresql":
        pytest.skip("requires Postgres transaction abort semantics")
    token, _ = mint_token("cache@example.com", kind="ingest", db_path=fresh_db.db_path)
    client = TestClient(api_module.app, headers={"x-tokenage-token": token})
    assert client.post(
        "/otlp/v1/logs",
        json=_numeric_otlp_body(
            "claude", model="unpriced-cache-test", cache_creation_1h_tokens=-1
        ),
    ).is_success
    assert drain() == 1
    with Session(engine) as db:
        row = db.scalars(select(Usage)).one()
        assert row.price_snapshot_id is None
        assert row.cache_creation_1h_tokens is None
    monkeypatch.setitem(
        MODEL_COSTS, "unpriced-cache-test", ModelCost(0, 0, 0, 5, cache_write_1h=8)
    )
    assert client.post(
        "/ingest/v1/usage",
        json=dict(
            ts=1800000000000000,
            provider="upstream",
            model="unpriced-cache-test",
            endpoint="/v1/messages",
            client_source="claude",
            prompt_tokens=100,
            completion_tokens=40,
            cached_tokens=20,
            cache_creation_tokens=10,
            cache_creation_1h_tokens=4,
            total_tokens=150,
            status=200,
        ),
    ).is_success

    def fail_snapshot(*, session, **kwargs):
        session.execute(text(statement))

    monkeypatch.setattr(snapshots, "ensure_price_snapshot", fail_snapshot)
    # lock_not_available must roll back the pass and leave the event queued.
    statement = "DO $$ BEGIN RAISE lock_not_available; END $$"
    assert drain() == 0
    with Session(engine) as db:
        assert db.scalars(select(Usage)).one().cache_creation_1h_tokens is None
    # A permanent error on retry must roll back just the snapshot.
    statement = "SELECT 1 / 0"
    assert drain() == 1
    with Session(engine) as db:
        row = db.scalars(select(Usage)).one()
        assert row.price_snapshot_id is None
        assert row.cache_creation_1h_tokens == 4
        for table in (Usage, UsageHourly, SessionRecord):
            assert db.scalars(select(table)).one().total_cost_usd == Decimal("0.000062")


def test_recalculation_survives_a_separate_snapshot_failure(fresh_db, monkeypatch):
    import time

    from sqlalchemy.exc import OperationalError

    from src.auth.tokens import mint_token
    from src.database import recalculate_usage_cost
    from src.database.models import Usage
    from src.pricing import snapshots
    from src.pricing.models import ModelCost

    _, user = mint_token("recalc@example.com", kind="ingest", db_path=fresh_db.db_path)
    engine = fresh_db.database_module.get_engine(fresh_db.db_path)
    with Session(engine) as session:
        session.add(
            Usage(
                id="recalc",
                user_id=user.id,
                ts=time.time_ns() // 1000,
                provider="p",
                model="m",
                endpoint="e",
                prompt_tokens=1_000_000,
            )
        )
        session.commit()

    def locked(**_):
        raise OperationalError("insert", {}, Exception("database is locked"))

    monkeypatch.setattr(snapshots, "ensure_price_snapshot", locked)
    recalculate_usage_cost(
        "recalc",
        user_id=user.id,
        model_costs={"m": ModelCost(4, 0, 0)},
        model_cost_sources={"m": "litellm"},
        db_path=fresh_db.db_path,
    )
    with Session(engine) as session:
        row = session.get(Usage, "recalc")
        assert row.total_cost_usd == 4
        assert row.price_snapshot_id is None
