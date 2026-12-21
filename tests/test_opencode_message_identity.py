"""Assert one usage per distinct assistant message, including across deliveries."""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import ingest_write


@pytest.fixture(params=["opencode", "kilo"])
def source(request):
    return request.param


def _deliver(
    source,
    mid="msg_a",
    offset=0,
    latency=300,
    *,
    error=False,
    input_tokens=10,
    session_id="ses_test",
):
    from src import otlp

    attrs = {
        "event.name": f"{source}.message_completed",
        "model": "test-model",
        "provider": "openai",
    }
    if session_id is not None:
        attrs["session.id"] = session_id
    if error:
        attrs["http.response.status_code"] = 429
    else:
        attrs.update(
            input_token_count=input_tokens,
            output_token_count=2,
            total_token_count=input_tokens + 2,
            cached_token_count=0,
            duration_ms=latency,
        )
    if mid is not None:
        attrs["message.id"] = mid
    record = {
        "timeUnixNano": str((1750000000000 + offset) * 1000000),
        "attributes": [
            {
                "key": key,
                "value": {"intValue" if isinstance(v, int) else "stringValue": v},
            }
            for key, v in attrs.items()
        ],
    }
    assert otlp.accepts_record(source, record)
    clean = otlp._queue_record(record, source)
    assert otlp._attr(clean["attributes"], "message.id") == mid
    ingest_write(otlp._parse_log_record, clean, source, "", user_id="u", device_id="d")


def _proxy():
    from client.proxy.usage import extract_usage
    from src.recorder import record_usage

    return ingest_write(
        record_usage,
        ts=1750000000000000,
        client_source="opencode",
        endpoint="/v1/chat/completions",
        provider="openai",
        model="test-model",
        status=200,
        latency_ms=300,
        **extract_usage({"prompt_tokens": 10, "completion_tokens": 2}),
        user_id="u",
        device_id="d",
    )


def _rows(fresh_db):
    from src.database.models import Usage

    with Session(fresh_db.database_module.get_engine(fresh_db.db_path)) as session:
        return session.scalars(select(Usage)).all()


def test_distinct_messages_with_same_shape(fresh_db, source):
    _deliver(source)
    _deliver(source, "msg_b", offset=500)
    assert len(_rows(fresh_db)) == 2


def test_distinct_errors_without_tokens_or_latency(fresh_db, source):
    _deliver(source, error=True)
    _deliver(source, "msg_b", offset=500, error=True)
    rows = _rows(fresh_db)
    assert len(rows) == 2
    for row in rows:
        assert row.status == 429
        assert row.total_tokens == 0
        assert row.latency_ms is None


@pytest.mark.parametrize("latency", [300, 299])
def test_replay(fresh_db, source, latency):
    _deliver(source)
    _deliver(source, latency=latency)
    assert len(_rows(fresh_db)) == 1


def test_proxy_first_then_replays(fresh_db, source):
    proxy = _proxy()
    for latency in (300, 300, 299):
        _deliver(source, latency=latency)
        (row,) = _rows(fresh_db)
        assert row.id == proxy.id
        assert row.session_id == "ses_test"


def test_proxy_first_distinct_messages_share_proxy_row(fresh_db, source):
    proxy = _proxy()
    _deliver(source)
    _deliver(source, "msg_b", offset=500)
    # Known limitation: proxy-first merges don't persist the message id; see follow-up
    (row,) = _rows(fresh_db)
    assert row.id == proxy.id
    assert row.session_id == "ses_test"


def test_otlp_first(fresh_db, source):
    _deliver(source)
    _proxy()
    (row,) = _rows(fresh_db)
    assert row.endpoint == "otlp"
    assert row.session_id == "ses_test"


@pytest.mark.parametrize("mid", [None, "", "x" * 257], ids=["missing", "empty", "long"])
def test_invalid_id_uses_shape(fresh_db, source, mid):
    _deliver(source, None)
    _deliver(source, mid, offset=500)
    assert len(_rows(fresh_db)) == 1


def test_source_namespaces_preserve_dsh_identity(fresh_db):
    for source in ("opencode", "kilo", "dsh"):
        _deliver(source)
    rows = _rows(fresh_db)
    assert len(rows) == 3
    dsh = next(row for row in rows if row.client_source == "dsh")
    assert dsh.id == str(uuid.uuid5(uuid.NAMESPACE_URL, "u\0d\0ses_test\0msg_a"))


def test_legacy_key_with_colon_does_not_alias_scoped_key(fresh_db):
    _deliver("opencode", "msg_a")
    _deliver("dsh", "opencode:msg_a")
    assert len({row.id for row in _rows(fresh_db)}) == 2


def test_legacy_key_with_nul_does_not_alias_scoped_key(fresh_db):
    _deliver("dsh", "opencode\0msg_a", input_tokens=20)
    _deliver("dsh", "opencode\0msg_a", input_tokens=21)
    _deliver("opencode", "msg_a")
    assert len(_rows(fresh_db)) == 2


def test_missing_session_does_not_alias_literal_none(fresh_db):
    _deliver("opencode", session_id=None)
    _deliver("opencode", session_id="None")
    assert len(_rows(fresh_db)) == 2


def test_nul_in_session_does_not_alias_nul_in_message_id(fresh_db):
    engine = fresh_db.database_module.get_engine(fresh_db.db_path)
    if engine.dialect.name == "postgresql":
        pytest.skip("PostgreSQL text columns cannot store NUL in a session ID")
    _deliver("opencode", "msg_a", session_id="ses_test\0opencode")
    _deliver("opencode", "opencode\0msg_a")
    assert len(_rows(fresh_db)) == 2
    _deliver("opencode", "opencode\0msg_a", input_tokens=20)
    assert len(_rows(fresh_db)) == 2
