"""Postgres tests for the tenancy schema (docs/quick/postgres-testing.md).

Every test in this module skips unless TOKENAGE_TEST_PG_URL points at a
dedicated scratch database. The CI "Postgres" job sets it.
"""

from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import INTEGER, BigInteger, inspect, select, text
from sqlalchemy.orm import Session

TS_2026_04_17_10 = 1776420000000000


def _table_column_names(engine, table_name: str) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns(table_name)}


def _hourly_row(engine):
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT user_id, request_count, prompt_tokens FROM usage_hourly "
                "ORDER BY id"
            )
        ).all()


def _make_usage(*, user_id: str = "u0", **overrides):
    from src.database.models import Usage

    fields = dict(
        ts=TS_2026_04_17_10,
        provider="anthropic",
        model="claude-sonnet-4-6",
        user_id=user_id,
        client_source="claude-code",
        session_id="sess-1",
        endpoint="/v1/messages",
        prompt_tokens=100,
        prompt_length=500,
        completion_tokens=50,
        reasoning_tokens=0,
        cached_tokens=0,
        total_tokens=150,
        latency_ms=200,
        ttft_ms=50,
        input_cost_usd=0.001,
        output_cost_usd=0.002,
        total_cost_usd=0.003,
        status=200,
    )
    fields.update(overrides)
    return Usage(device_id="test-device", **fields)


def _seed_users(engine, *user_ids: str) -> None:
    # _make_usage rows reference device "test-device"; seed it under the first
    # user so the usage/usage_hourly FK resolves.
    with engine.begin() as connection:
        for user_id in user_ids:
            connection.execute(
                text(
                    "INSERT INTO users (id, email, created_at) VALUES (:id, :email, 0)"
                ),
                {"id": user_id, "email": f"{user_id}@example.com"},
            )
        connection.execute(
            text(
                "INSERT INTO devices (id, user_id, installation_hash, device_name, "
                "created_at) VALUES ('test-device', :user_id, 'test-device', "
                "'test-device', 0) ON CONFLICT (id) DO NOTHING"
            ),
            {"user_id": user_ids[0]},
        )


def test_fresh_migrate_creates_tenancy_shapes(pg_db, pg_engine):
    from src.schema_migrations import migrate_database

    migrate_database(pg_db)

    for table in ("usage", "usage_hourly", "sessions", "tool_calls"):
        columns = {c["name"]: c for c in inspect(pg_engine).get_columns(table)}
        assert columns["user_id"]["nullable"] is False

    hourly_indexes = {
        index["name"]: index for index in inspect(pg_engine).get_indexes("usage_hourly")
    }
    assert hourly_indexes["uq_usage_hourly"]["unique"]

    for table, index_name in [
        ("usage", "ix_usage_user_id"),
        ("sessions", "ix_sessions_user_id"),
        ("tool_calls", "ix_tool_calls_user_id"),
        ("sessions", "ix_sessions_started_desc"),
    ]:
        assert index_name in {
            index["name"] for index in inspect(pg_engine).get_indexes(table)
        }

    assert migrate_database(pg_db) == []


def test_migrate_adds_hourly_cache_count_once(pg_db, pg_engine):
    from src.schema_migrations import migrate_database

    _seed_users(pg_engine, "u0")
    with pg_engine.begin() as conn:
        conn.execute(text("ALTER TABLE usage DROP COLUMN cache_creation_1h_tokens"))
        conn.execute(
            text(
                "INSERT INTO usage (id, user_id, ts, provider, model, endpoint, cache_creation_tokens) "
                "VALUES ('old', 'u0', 0, 'p', 'm', 'otlp', 10)"
            )
        )
    assert migrate_database(pg_db) == ["usage.cache_creation_1h_tokens"]
    with pg_engine.connect() as conn:
        assert conn.execute(
            text("SELECT cache_creation_tokens, cache_creation_1h_tokens FROM usage")
        ).one() == (10, None)
    assert migrate_database(pg_db) == []


def test_migrate_tightens_a_nullable_tenancy_schema(pg_db, pg_engine):
    """A pre-NOT-NULL database: nullable user_id, no sessions FK. migrate_database converges it and is then a no-op."""
    from src.schema_migrations import migrate_database

    migrate_database(pg_db)
    with pg_engine.begin() as connection:
        for table in (
            "usage",
            "usage_hourly",
            "sessions",
            "tool_calls",
        ):
            connection.execute(
                text(f"ALTER TABLE {table} ALTER COLUMN user_id DROP NOT NULL")
            )
        for fk in inspect(connection).get_foreign_keys("sessions"):
            if fk["constrained_columns"] == ["user_id"]:
                connection.execute(
                    text(f'ALTER TABLE sessions DROP CONSTRAINT "{fk["name"]}"')
                )

    changes = set(migrate_database(pg_db))

    assert "sessions.user_id_fk" in changes
    assert "usage.user_id_not_null" in changes
    for table in ("usage", "usage_hourly", "sessions", "tool_calls"):
        columns = {c["name"]: c for c in inspect(pg_engine).get_columns(table)}
        assert columns["user_id"]["nullable"] is False
    assert migrate_database(pg_db) == []


def test_upsert_hourly_aggregate_on_conflict_sums(pg_db, pg_engine):
    _seed_users(pg_engine, "u0", "u1")

    _upsert_hourly(_make_usage(), db_path=pg_db)
    _upsert_hourly(
        _make_usage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
        db_path=pg_db,
    )

    rows = _hourly_row(pg_engine)
    assert len(rows) == 1
    assert rows[0].user_id == "u0"
    assert rows[0].request_count == 2
    assert rows[0].prompt_tokens == 120

    _upsert_hourly(_make_usage(user_id="u1", prompt_tokens=7), db_path=pg_db)
    _upsert_hourly(
        _make_usage(user_id="u1", prompt_tokens=1, status=429), db_path=pg_db
    )

    rows = _hourly_row(pg_engine)
    assert len(rows) == 2
    by_user = {row.user_id: row for row in rows}
    assert by_user["u0"].request_count == 2
    assert by_user["u0"].prompt_tokens == 120
    assert by_user["u1"].request_count == 2
    assert by_user["u1"].prompt_tokens == 8


def test_upsert_hourly_aggregate_concurrent_writes_sum(pg_db, pg_engine):
    _seed_users(pg_engine, "u0")

    thread_count = 8

    def worker():
        _upsert_hourly(
            _make_usage(prompt_tokens=1, completion_tokens=0, total_tokens=1),
            db_path=pg_db,
        )

    threads = [threading.Thread(target=worker) for _ in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    rows = _hourly_row(pg_engine)
    assert len(rows) == 1
    assert rows[0].request_count == thread_count
    assert rows[0].prompt_tokens == thread_count


def test_session_upsert_isolates_tenants_and_fails_cleanly_on_collision(
    pg_db, pg_engine
):
    from sqlalchemy.orm import Session as OrmSession

    from src.database.engine import get_engine
    from src.database.sessions import get_session_record, upsert_session_from_usage

    _seed_users(pg_engine, "u1", "u2", "u3")
    upsert_session_from_usage(_make_usage(user_id="u1"), db_path=pg_db)
    upsert_session_from_usage(
        _make_usage(session_id="sess-2", user_id="u2"), db_path=pg_db
    )

    engine = get_engine(pg_db)
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT session_id, user_id FROM sessions ORDER BY session_id")
        ).all()
    assert rows == [("sess-1", "u1"), ("sess-2", "u2")]

    with OrmSession(engine) as session:
        record_u1 = get_session_record(session, "sess-1", user_id="u1")
        assert record_u1 is not None
        assert record_u1.user_id == "u1"
        assert get_session_record(session, "sess-2", user_id="u2").user_id == "u2"
        assert get_session_record(session, "sess-1", user_id="u3") is None

    # Tenant-poison guard: a second user writing the same session_id is
    # skipped (bare session_id PK) instead of polluting the first user's row.
    upsert_session_from_usage(_make_usage(user_id="u2"), db_path=pg_db)
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT user_id FROM sessions WHERE session_id = 'sess-1'")
        ).one()
    assert row.user_id == "u1"


def _upsert_hourly(usage, db_path=None):
    from sqlalchemy.orm import Session

    from src.database import get_engine
    from src.database.usage import upsert_hourly_aggregate

    with Session(get_engine(db_path)) as session:
        upsert_hourly_aggregate(session, usage)
        session.commit()


def _rollup_counters():
    from src.database.models import SessionRecord, UsageHourly

    return {
        model.__tablename__: [
            c.name
            for c in model.__table__.columns
            if isinstance(c.type, BigInteger) and c.server_default is not None
        ]
        for model in (UsageHourly, SessionRecord)
    }


def _set_rollup_types(engine, sql_type, *, partial=False):
    with engine.begin() as connection:
        for table, names in _rollup_counters().items():
            if partial:
                names = ["total_tokens"]
            clauses = ", ".join(
                f"ALTER COLUMN {name} TYPE {sql_type}" for name in names
            )
            connection.execute(text(f"ALTER TABLE {table} {clauses}"))


def _assert_rollups_widened(engine):
    for table, names in _rollup_counters().items():
        columns = {c["name"]: c["type"] for c in inspect(engine).get_columns(table)}
        assert all(isinstance(columns[name], BigInteger) for name in names)
        if table == "usage_hourly":
            assert isinstance(columns["id"], INTEGER)


def _assert_session_totals(session, record, expected_count):
    from src.database.models import Usage
    from src.database.sessions import _session_record_kwargs

    usages = list(
        session.scalars(
            select(Usage)
            .where(
                Usage.session_id == record.session_id, Usage.user_id == record.user_id
            )
            .order_by(Usage.ts, Usage.id)
        )
    )
    rebuilt = _session_record_kwargs(
        record.session_id, usages, now="", missing_ttft_as_zero=True
    )
    assert len(usages) == expected_count
    for name in [
        *_rollup_counters()["sessions"],
        "total_cost_usd",
        "avg_latency_ms",
        "avg_ttft_ms",
        "ended",
    ]:
        assert getattr(record, name) == rebuilt[name], name


@pytest.mark.parametrize("counter", ["total_tokens", "latency_sum_ms"])
def test_migrate_widens_rollups_and_repairs_overflow(pg_db, pg_engine, counter):
    from src.database.models import SessionRecord
    from src.database.usage import log_usage
    from src.schema_migrations import migrate_database

    _seed_users(pg_engine, "u0", "other")
    _set_rollup_types(pg_engine, "INTEGER")

    near_limit = 2**31 - 100
    field = "latency_ms" if counter == "latency_sum_ms" else counter
    with Session(pg_engine) as session, session.begin():
        log_usage(_make_usage(status=None, **{field: near_limit}), session)
        record = session.get(SessionRecord, "sess-1")
        record.project_name = "keep"
        record.tool_calls_json = '{"read": 2}'
        record.client_source = "original"
        record.started -= 1
        record.models_json = '{"original": 1}'
        # The next hour fits its own bucket but overflows the session savepoint.
        log_usage(
            _make_usage(
                ts=TS_2026_04_17_10 + 3_600_000_000,
                status=400,
                ttft_ms=None,
                cached_tokens=15,
                cache_creation_tokens=5,
            ),
            session,
        )
        session.add(_make_usage(user_id="other"))
    with Session(pg_engine) as session:
        assert getattr(session.get(SessionRecord, "sess-1"), counter) == near_limit

    expected = ["sessions.repair_counters"]
    if counter == "latency_sum_ms":
        # Simulate a manual upgrade that skipped the repair.
        _set_rollup_types(pg_engine, "BIGINT")
    else:
        expected.insert(0, "rollup_counters.bigint")
    assert migrate_database(pg_db) == expected
    _assert_rollups_widened(pg_engine)
    with Session(pg_engine) as session:
        record = session.get(SessionRecord, "sess-1")
        _assert_session_totals(session, record, 2)
        assert record.project_name == "keep"
        assert record.tool_calls_json == '{"read": 2}'
        assert record.client_source == "original"
        assert record.models_json == '{"original": 1}'
        assert record.started == TS_2026_04_17_10 - 1
    assert migrate_database(pg_db) == []


def test_repair_waits_for_ingest_before_reading_usage(pg_db, pg_engine):
    from concurrent.futures import ThreadPoolExecutor

    from src.database.models import SessionRecord
    from src.database.usage import log_usage
    from src.schema_migrations import migrate_database

    _seed_users(pg_engine, "u0", "other")
    with Session(pg_engine) as session, session.begin():
        log_usage(_make_usage(total_tokens=2**30), session)
        # Two missed increments keep the old UPDATE guard true after ingest.
        session.add_all([_make_usage(), _make_usage(), _make_usage(user_id="other")])

    with ThreadPoolExecutor(max_workers=1) as pool, Session(pg_engine) as ingest:
        log_usage(_make_usage(total_tokens=500), ingest)
        repair = pool.submit(migrate_database, pg_db)
        deadline = time.monotonic() + 10
        while not ingest.scalar(
            text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )
        ):
            assert not repair.done() and time.monotonic() < deadline
            time.sleep(0.01)
        ingest.commit()
        assert repair.result(timeout=10) == ["sessions.repair_counters"]

    with Session(pg_engine) as session:
        record = session.get(SessionRecord, "sess-1")
        _assert_session_totals(session, record, 4)


def test_repair_empty_and_null_usage(pg_db, pg_engine):
    from src.database.models import SessionRecord
    from src.schema_migrations import migrate_database

    _seed_users(pg_engine, "u0")
    with Session(pg_engine) as session, session.begin():
        for sid in ("empty", "sess-1"):
            session.add(
                SessionRecord(
                    session_id=sid,
                    user_id="u0",
                    started=1,
                    ended=1,
                    updated_at="",
                    request_count=1,
                    total_tokens=2**30,
                    latency_sum_ms=100,
                )
            )
        session.add_all(
            [_make_usage(latency_ms=None, total_tokens=None) for _ in range(2)]
        )

    assert migrate_database(pg_db) == ["sessions.repair_counters"]
    with Session(pg_engine) as session:
        empty = session.get(SessionRecord, "empty")
        assert (empty.request_count, empty.total_tokens) == (1, 2**30)
        record = session.get(SessionRecord, "sess-1")
        assert (record.request_count, record.total_tokens) == (2, 0)
        assert record.latency_sum_ms == record.avg_latency_ms == 0


def test_bigint_rollup_sums_are_integers(pg_db, pg_engine):
    from src.database.sessions import SessionFilters, aggregate_session_distribution
    from src.database.usage import _rollup, log_usage

    _seed_users(pg_engine, "u0")
    with Session(pg_engine) as session, session.begin():
        log_usage(_make_usage(total_tokens=2**31 - 100), session)
        log_usage(_make_usage(), session)
    (hourly,) = _rollup(user_id="u0", db_path=pg_db)
    distribution = aggregate_session_distribution(
        filters=SessionFilters(user_id="u0"), db_path=pg_db
    )
    (agent,) = distribution["by_agent"]
    for row, count in [(hourly, "requests"), (agent, "session_count")]:
        assert row["total_tokens"] == 2**31 + 50
        assert isinstance(row["total_tokens"], int)
        assert isinstance(row[count], int)


def test_rollup_lock_timeout_only_rolls_back_blocked_table(pg_db, pg_engine):
    from src.schema_migrations import migrate_database

    _set_rollup_types(pg_engine, "INTEGER", partial=True)
    with pg_engine.connect() as blocker:
        blocker.execute(text("SELECT * FROM sessions"))
        with pytest.raises(RuntimeError, match="sessions.*lock timeout.*5s.*retry"):
            migrate_database(pg_db)
    for table, expected in [("usage_hourly", BigInteger), ("sessions", INTEGER)]:
        columns = {c["name"]: c["type"] for c in inspect(pg_engine).get_columns(table)}
        assert isinstance(columns["total_tokens"], expected)


def test_concurrent_rollup_migrations(pg_db, pg_engine):
    from concurrent.futures import ThreadPoolExecutor

    from src.schema_migrations import migrate_database

    _set_rollup_types(pg_engine, "INTEGER", partial=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(migrate_database, [pg_db, pg_db]))
    assert all(result in ([], ["rollup_counters.bigint"]) for result in results)
    assert any(results)
    _assert_rollups_widened(pg_engine)
    assert migrate_database(pg_db) == []
