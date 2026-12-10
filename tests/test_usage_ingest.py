"""POST /ingest/v1/usage: ingest-token-only usage reports from the client proxy."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import asgi_post, drain


def _report(**overrides) -> dict:
    report = {
        "provider": "anthropic",
        "model": "test-model",
        "endpoint": "/v1/messages",
        "client_source": "claude-code",
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "prompt_length": 42,
        "latency_ms": 900,
        "ttft_ms": 120,
        "status": 200,
        "base_url": "https://api.anthropic.com",
        "tool_calls": [{"tool_use_id": "toolu_1", "tool_name": "Bash"}],
    }
    report.update(overrides)
    return report


def _token(fresh_db, kind="ingest", email="a@example.com"):
    from src.auth.tokens import mint_token

    token, user = mint_token(email, kind=kind, db_path=fresh_db.db_path)
    return token, user


def _rows(fresh_db, _unused=None):
    from src.database import get_engine
    from src.database.models import ToolCall, Usage

    with Session(get_engine(fresh_db.db_path)) as s:
        return (
            s.execute(select(Usage)).scalars().all(),
            s.execute(select(ToolCall)).scalars().all(),
        )


def test_valid_report_is_recorded_priced_and_attributed(
    api_module, fresh_db, monkeypatch
):
    from src.pricing import costs
    from src.pricing.models import ModelCost

    monkeypatch.setitem(
        costs.MODEL_COSTS,
        "test-model",
        ModelCost(input=1, output=2, cache_read=0.25, cache_write=0.5),
    )
    monkeypatch.setitem(costs.MODEL_COST_SOURCES, "test-model", "test")
    token, user = _token(fresh_db)
    r = TestClient(api_module.app).post(
        "/ingest/v1/usage", json=_report(), headers={"x-tokenage-token": token}
    )
    drain()
    assert r.status_code == 204
    usage, tools = _rows(fresh_db, None)
    assert len(usage) == 1
    row = usage[0]
    assert row.user_id == user.id
    assert row.prompt_tokens == 1000 and row.endpoint == "/v1/messages"
    assert row.total_cost_usd > 0  # server-priced
    assert row.ttft_ms == 120
    assert [(t.tool_use_id, t.tool_name, t.usage_id) for t in tools] == [
        (f"{user.id}:toolu_1", "bash", row.id)
    ]


def test_missing_or_bad_token_is_rejected(api_module, fresh_db):
    client = TestClient(api_module.app)
    # loopback owner without a token must not be accepted
    assert client.post("/ingest/v1/usage", json=_report()).status_code == 401
    bad = {"x-tokenage-token": "tokenage_ingest_nope"}
    assert (
        client.post("/ingest/v1/usage", json=_report(), headers=bad).status_code == 401
    )
    assert _rows(fresh_db, None)[0] == []


def test_non_ingest_tokens_and_cookies_are_rejected(api_module, fresh_db):
    client = TestClient(api_module.app)
    web, _ = _token(fresh_db, kind="web")
    for kwargs in (
        {"headers": {"x-tokenage-token": web}},
        {"headers": {"Authorization": f"Bearer {web}"}},
        {"cookies": {"tokenage_session": web}},
    ):
        r = client.post("/ingest/v1/usage", json=_report(), **kwargs)
        assert r.status_code == 401
    assert _rows(fresh_db, None)[0] == []


def test_malformed_payload_is_422(api_module, fresh_db):
    token, _ = _token(fresh_db)
    client = TestClient(api_module.app)
    h = {"x-tokenage-token": token}
    assert (
        client.post("/ingest/v1/usage", json={"model": "x"}, headers=h).status_code
        == 422
    )
    r = client.post("/ingest/v1/usage", json=_report(prompt_tokens=-1), headers=h)
    assert r.status_code == 422


@pytest.mark.parametrize("provider", ["local", "google"])
def test_ingest_works_under_every_auth_provider(
    api_module, fresh_db, monkeypatch, provider
):
    import src.config.app

    monkeypatch.setitem(
        src.config.app.CONFIG, "auth", {"provider": provider, "allowlist": []}
    )
    token, _ = _token(fresh_db)
    client = TestClient(api_module.app)
    h = {"x-tokenage-token": token}
    assert client.post("/ingest/v1/usage", json=_report(), headers=h).status_code == 204
    drain()
    assert client.post("/ingest/v1/usage", json=_report()).status_code == 401


def test_usage_ingest_is_rate_limited_per_token(api_module, fresh_db, monkeypatch):
    from src.config.app import CONFIG

    monkeypatch.setitem(CONFIG["rate_limits"], "ingest_per_minute", 1)
    token1, _ = _token(fresh_db)
    token2, _ = _token(fresh_db, email="b@example.com")
    client = TestClient(api_module.app)
    post = lambda t: client.post(  # noqa: E731
        "/ingest/v1/usage", json=_report(), headers={"x-tokenage-token": t}
    )

    assert post(token1).status_code == 204
    limited = post(token1)
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
    assert post(token2).status_code == 204  # other tokens unaffected


def test_redelivered_report_does_not_double_count_tool_calls(api_module, fresh_db):
    token, user = _token(fresh_db)
    client = TestClient(api_module.app)
    report = _report(tool_calls=[{"tool_use_id": "toolu_dup", "tool_name": "Bash"}])
    for _ in range(2):
        r = client.post(
            "/ingest/v1/usage", json=report, headers={"x-tokenage-token": token}
        )
        drain()
        assert r.status_code == 204
    usage, tools = _rows(fresh_db, None)
    assert len(usage) == 2  # the report itself is not deduplicated
    assert [t.tool_use_id for t in tools] == [f"{user.id}:toolu_dup"]
    assert tools[0].usage_id in {u.id for u in usage}


@pytest.mark.parametrize("headers", [{}, {"x-tokenage-token": "invalid"}])
def test_authentication_precedes_body_read(api_module, monkeypatch, headers):
    async def unread(_request):
        pytest.fail("unauthenticated request body was read")

    monkeypatch.setattr(api_module, "_read_capped_json", unread)
    response = TestClient(api_module.app).post(
        "/ingest/v1/usage", content=b"invalid", headers=headers
    )
    assert response.status_code == 401


@pytest.mark.parametrize("declared", [True, False])
def test_oversized_body_rejected_before_validation(
    api_module, fresh_db, monkeypatch, declared
):
    from protocol.usage_report import UsageReport
    from src.config.app import CONFIG

    monkeypatch.setitem(CONFIG, "otlp", {"max_body_bytes": 128})
    token, _ = _token(fresh_db)

    def unvalidated(*args, **kwargs):
        pytest.fail("oversized body reached validation")

    monkeypatch.setattr(UsageReport, "model_validate", unvalidated)
    headers = {"x-tokenage-token": token}
    if declared:
        from starlette.requests import Request

        async def unread(_request):
            pytest.fail("declared oversized body was read")
            yield b""

        monkeypatch.setattr(Request, "stream", unread)
        headers["content-length"] = "129"
        body = b"x" * 129
    else:
        body = iter([b"x" * 64, b"x" * 65])
    response = TestClient(api_module.app).post(
        "/ingest/v1/usage", content=body, headers=headers
    )
    assert response.status_code == 413


def test_oversized_chunked_body_rejected_before_validation(
    api_module, fresh_db, monkeypatch
):
    """Two ASGI messages, each under the cap: the byte count is cumulative."""
    from protocol.usage_report import UsageReport
    from src.config.app import CONFIG

    monkeypatch.setitem(CONFIG, "otlp", {"max_body_bytes": 128})
    token, _ = _token(fresh_db)

    def unvalidated(*args, **kwargs):
        pytest.fail("oversized body reached validation")

    monkeypatch.setattr(UsageReport, "model_validate", unvalidated)
    headers = {"x-tokenage-token": token}
    assert (
        asgi_post(api_module.app, "/ingest/v1/usage", [b"x" * 64, b"x" * 65], headers)
        == 413
    )


CHUNKED = [(b"transfer-encoding", b"chunked")]
EXPECT = [(b"content-length", b"192"), (b"expect", b"100-continue")]


@pytest.mark.parametrize(
    "path,headers",
    [
        ("/otlp/v1/logs", CHUNKED),
        ("/otlp/v1/logs", EXPECT),
        ("/ingest/v1/usage", CHUNKED),
        ("/no-such-route", CHUNKED),
        ("/metrics", CHUNKED),
        ("/ingest/v1/usage", "raises"),
    ],
)
def test_early_reply_reads_the_whole_body_first(
    api_module, fresh_db, monkeypatch, path, headers
):
    """A reply sent before the body is read must not leave the upload unread:
    the server would reset the connection and a proxy would count that against
    the node."""
    import asyncio

    if headers == "raises":
        # An unhandled error: Starlette's outermost 500 handler replies.
        def fail(request):
            raise RuntimeError("boom")

        monkeypatch.setattr(api_module, "resolve_ingest_request_async", fail)
        headers = CHUNKED

    events: list[str] = []
    messages = [
        {"type": "http.request", "body": b"x" * 64, "more_body": more}
        for more in (True, True, False)
    ]

    async def receive():
        if not messages:
            await asyncio.sleep(3600)  # the client sends nothing more
        events.append("body")
        return messages.pop(0)

    async def send(message):
        events.append(message["type"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("203.0.113.1", 50000),
        "server": ("localhost", 80),
    }
    try:
        asyncio.run(asyncio.wait_for(api_module.app(scope, receive, send), 10))
    except RuntimeError as error:
        assert str(error) == "boom"  # re-raised after the 500 is sent
    assert events[:4] == ["body", "body", "body", "http.response.start"]


def test_ingest_usage_openapi_documents_the_request_body(api_module):
    from protocol.usage_report import UsageReport

    schema = api_module.app.openapi()
    request_body = schema["paths"]["/ingest/v1/usage"]["post"]["requestBody"]
    assert request_body["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/UsageReport"
    }
    model = schema["components"]["schemas"]["UsageReport"]
    assert set(model["properties"]) == set(UsageReport.model_fields)


@pytest.mark.parametrize(
    "body", [b"not-json-private-marker", b'{"model":"private-marker"}', b"[]"]
)
def test_validation_does_not_echo_input(api_module, fresh_db, body):
    token, _ = _token(fresh_db)
    response = TestClient(api_module.app).post(
        "/ingest/v1/usage", content=body, headers={"x-tokenage-token": token}
    )
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid usage report"}


def test_deeply_nested_json_returns_static_422(api_module, fresh_db):
    token, _ = _token(fresh_db)
    response = TestClient(api_module.app).post(
        "/ingest/v1/usage", content=b"[" * 200_000, headers={"x-tokenage-token": token}
    )
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid usage report"}


def test_auth_lookup_timeout_returns_503(api_module, monkeypatch):
    import time

    import src.ratelimit as ratelimit

    monkeypatch.setattr(ratelimit, "AUTH_LOOKUP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(ratelimit, "resolve_ingest_user", lambda _r: time.sleep(0.05))
    response = TestClient(api_module.app).post(
        "/ingest/v1/usage", json=_report(), headers={"x-tokenage-token": "x"}
    )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ("https://user:pw@api.example.com:8443/v1?key=x", "https://api.example.com"),
        ("http://10.0.0.5:11434/v1", None),
        ("http://localhost:4000", None),
        ("https://8.8.8.8/v1", None),
    ],
)
def test_proxy_base_url_is_stored_host_only(api_module, fresh_db, sent, stored):
    """Whatever an older client sends: host only, never a private one or an IP."""
    from src.database import get_engine
    from src.database.models import BaseUrl

    token, _ = _token(fresh_db)
    r = TestClient(api_module.app).post(
        "/ingest/v1/usage",
        json=_report(base_url=sent),
        headers={"x-tokenage-token": token},
    )
    drain()
    assert r.status_code == 204
    with Session(get_engine(fresh_db.db_path)) as s:
        urls = s.execute(select(BaseUrl.base_url)).scalars().all()
    assert urls == ([stored] if stored else [])


@pytest.mark.parametrize(
    ("sent", "provider", "stored"),
    [
        ("http://10.0.0.5:11434/v1", "custom", "local"),
        ("https://10.0.0.0x5/v1", "custom", "local"),
        ("https://10.0.0.5.nip.io/v1", "custom", "local"),
        ("http://[::1]:11434/v1", "custom", "local"),
        ("http://10.0.0.5:11434/v1", "openai", "openai"),
        ("https://api.example.com/v1", "custom", "custom"),
        ("http://-bad/v1", "custom", "custom"),  # Malformed: not classified.
    ],
)
def test_proxy_custom_provider_with_private_host_is_local(
    api_module, fresh_db, sent, provider, stored
):
    """As new clients send it: a dropped private host makes `custom` `local`."""
    token, _ = _token(fresh_db)
    r = TestClient(api_module.app).post(
        "/ingest/v1/usage",
        json=_report(provider=provider, base_url=sent),
        headers={"x-tokenage-token": token},
    )
    drain()
    assert r.status_code == 204
    [usage], _ = _rows(fresh_db)
    assert usage.provider == stored
