import asyncio
import json
import logging
import re
import shlex
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware

from protocol import MAX_SUPPORTED_GENERATION, MIN_SUPPORTED_GENERATION
from protocol.device_status import (
    DeviceStatusReport,
    DeviceStatusResponse,
)
from protocol.events import EventBatch
from protocol.provider import (
    CUSTOM,
    LOCAL,
    base_url_host,
    reported_private_host,
    valid_host,
)
from protocol.usage_report import UsageReport
from src.config.app import CONFIG, _config_lock
from src.config.server_config import resolve_server_urls

from ._version import get_commit, get_version
from .auth import (
    _resolve_request_user,
    get_current_user,
)
from .auth import router as auth_router
from .auth.tokens import list_user_devices, set_device_status
from .client_versions import cached_client_versions
from .database import (
    Device,
    SessionFilters,
    User,
    aggregate_daily_by_dimension,
    aggregate_session_context,
    aggregate_session_distribution,
    aggregate_session_projects,
    aggregate_usage_by_period,
    count_sessions,
    count_usage,
    delete_model_price,
    distinct_client_sources,
    distinct_tool_names,
    fetch_recent_usage,
    fetch_session_selector_rows,
    fetch_sessions,
    fetch_tool_calls,
    get_usage_high_watermark_ts,
    init_db,
    list_model_prices,
    load_model_price_overrides,
    recalculate_usage_cost,
    reprice_estimated_rows,
    session_project_detail,
    summarize_sessions,
    summarize_tool_calls,
    summarize_usage_by_model,
    summarize_usage_by_provider,
    summarize_usage_by_source,
    summarize_usage_window,
    upsert_model_price,
)
from .database.usage import _iso_to_micros
from .ingest_queue import (
    TRANSIENT_DB_ERRORS,
    IngestQueueFull,
    consumer_lifespan,
    publish,
    queue_full_response,
    store_unavailable_response,
)
from .metrics import MetricsMiddleware
from .metrics import configure as configure_metrics
from .otlp import _read_capped_json
from .otlp import app as otlp_app
from .pricing.costs import resolve_cost_match
from .pricing.models import ResolvedCost
from .pricing.snapshots import enrich_rows
from .ratelimit import rate_limit_hit, resolve_ingest_request_async
from .utils import client_commit, client_version, normalize_model_name

logger = logging.getLogger(__name__)
USAGE_QUERY_LIMIT_MAX = 1000
LOCAL_CORS_ORIGIN_RE = re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")


def _check_date(value: str | None) -> str | None:
    """Reject a since/until the queries cannot parse: a 422, not a 500."""
    if value:  # the queries ignore an empty bound
        try:
            _iso_to_micros(value)
        except (ValueError, OverflowError):
            raise ValueError("must be an ISO-8601 date or datetime") from None
    return value


def _check_timezone(value: str | None) -> str | None:
    """A zone this server's tz database lacks falls back to `tz_offset`."""
    if value is not None:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            logger.debug("Unknown timezone %r; using tz_offset", value)
            return None
    return value


Timezone = Annotated[str | None, AfterValidator(_check_timezone)]
DateParam = Annotated[str | None, AfterValidator(_check_date)]
TzOffset = Annotated[str, Query(pattern=r"^[+-](0[0-9]|1[0-4]):[0-5][0-9]$")]
Granularity = Literal["day", "hour", "15m"]
# The sessions chart plots finer steps over short windows.
SessionGranularity = Literal["day", "hour", "15m", "5m"]
Dimension = Literal["model", "provider", "client_source", "device"]

AUTH_GATE_LOGIN_REQUIRED = {"detail": "login required"}

# API path prefixes. Requests under these prefixes are never rewritten to the
# SPA index, and they are the surface the auth gate classifies.
_SPA_API_PREFIXES = (
    "/auth/",
    "/usage",
    "/sessions",
    "/devices",
    "/evaluation-jobs",
    "/model-effectiveness",
    "/config/evaluation",
    "/poll/",
    "/local/",
    "/pricing",
    "/version",
    "/install.sh",
    "/ingest/",
    "/otlp/",
)

# Public: sign-in endpoints, /auth/me (the frontend probes it before login),
# and /version. Everything else API-shaped requires a resolved user.
AUTH_GATE_PUBLIC_PATHS = ("/auth/me", "/version", "/install.sh")

# FastAPI's interactive docs and schema are not in the public allowlist, so
# they are gated like any other API surface.
AUTH_GATE_EXTRA_GATED_PATHS = ("/docs", "/redoc", "/openapi.json")


def _request_user_id(request: Request) -> str:
    return get_current_user(request).id


def _parse_device_status_json(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        status = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return status if isinstance(status, dict) else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    cached_client_versions(wait=False)
    from .pricing.refresh import pricing_refresh_lifespan

    async with consumer_lifespan(), pricing_refresh_lifespan():
        yield


class _Api(FastAPI):
    """FastAPI app that documents the ingest request body.

    The ingest routes read the body themselves (to cap it), so FastAPI can't infer
    the request bodies: UsageReport and EventBatch are published in the OpenAPI
    components.
    """

    def openapi(self) -> dict:
        schema = super().openapi()
        schemas = schema.setdefault("components", {}).setdefault("schemas", {})
        for name, report_model in (
            ("UsageReport", UsageReport),
            ("EventBatch", EventBatch),
        ):
            model = report_model.model_json_schema(
                ref_template="#/components/schemas/{model}"
            )
            schemas.update(model.pop("$defs", {}))
            schemas[name] = model
        return schema


app = _Api(title="tokenage-api", lifespan=lifespan)
app.exception_handler(IngestQueueFull)(queue_full_response)
for error in TRANSIENT_DB_ERRORS:
    app.exception_handler(error)(store_unavailable_response)
app.include_router(auth_router)
# One process, one port: the collector keeps its own app (still runnable as
# `uvicorn src.otlp:app`). Starlette skips a mounted app's lifespan; ours runs
# init_db() and the shared ingest consumer.
app.mount("/otlp", otlp_app)


def _is_public_path(path: str) -> bool:
    """Public: sign-in endpoints, /auth/me, /version, SPA."""
    if not any(path.startswith(prefix) for prefix in _SPA_API_PREFIXES):
        return path not in AUTH_GATE_EXTRA_GATED_PATHS
    if path.startswith(("/ingest/", "/otlp/")):
        # Ingest routes and the mounted OTLP collector authenticate themselves:
        # ingest tokens only, which the user gate (cli/web tokens, loopback
        # owner) deliberately rejects, and they count against the ingest limit.
        return True
    if path.startswith(("/auth/google/", "/auth/cli/", "/auth/local/")):
        # CLI login endpoints are the credential-issuing surface: the
        # one-time code + PKCE verifier (or the Google flow itself) are the
        # credentials.
        return True
    return path in AUTH_GATE_PUBLIC_PATHS


class AuthGateMiddleware(BaseHTTPMiddleware):
    """Require a resolved user (token, or the local owner on direct loopback)
    for all API routes except the public allowlist. Data routes pass the user
    ID to database queries for per-user scoping."""

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            # CORS preflights carry no credentials (browsers never attach
            # them), so they can never authenticate. Let them through so the
            # usage_read_cors middleware can answer them; OPTIONS never
            # reaches route handlers with data.
            return await call_next(request)
        request.scope["spa_shared_page"] = _serves_spa_page(request)
        if _is_public_path(request.url.path) or request.scope["spa_shared_page"]:
            return await call_next(request)
        # Token lookup hits the database: keep it off the event loop, which the
        # mounted OTLP collector shares.
        try:
            resolved = await asyncio.to_thread(_resolve_request_user, request)
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code, content={"detail": exc.detail}
            )
        except TRANSIENT_DB_ERRORS as exc:
            # Middleware runs outside FastAPI's route exception handlers.
            return store_unavailable_response(request, exc)
        if resolved is None:
            return JSONResponse(
                status_code=401,
                content=AUTH_GATE_LOGIN_REQUIRED,
                headers={"Vary": "Accept, Sec-Fetch-Mode"}
                if request.url.path in _SPA_API_SHARED_PAGES
                else None,
            )
        user, auth_token = resolved
        # Limit per user and token kind so browsers can still revoke busy CLI tokens.
        if auth_token is not None:  # the loopback owner (no token) is exempt
            try:
                retry_after = await asyncio.to_thread(
                    rate_limit_hit, f"api:{user.id}:{auth_token.kind}", "api_per_minute"
                )
            except TRANSIENT_DB_ERRORS as exc:
                # Middleware runs outside FastAPI's route exception handlers.
                return store_unavailable_response(request, exc)
            if retry_after is not None:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "rate limit exceeded"},
                    headers={
                        "Retry-After": str(retry_after),
                        **(
                            {"Vary": "Accept, Sec-Fetch-Mode"}
                            if request.url.path in _SPA_API_SHARED_PAGES
                            else {}
                        ),
                    },
                )
        return await call_next(request)


class BodySizeLimitMiddleware:
    """413 any request body over otlp.max_body_bytes, chunked included, before
    routing: public routes (/auth/cli/*) parse bodies with no credential."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        max_body = CONFIG.get("otlp", {}).get("max_body_bytes", 2_000_000)
        too_large_response = JSONResponse(
            status_code=413, content={"detail": "request body too large"}
        )
        headers = dict(scope["headers"])
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > max_body:
            await too_large_response(scope, receive, send)
            return
        received = 0
        too_large = False
        started = False
        # Expect: 100-continue clients are drained too: the first receive()
        # sends 100 Continue, and a proxy may forward the header with the body.
        body_done = not declared and b"transfer-encoding" not in headers

        async def capped_receive():
            nonlocal received, too_large, body_done
            message = await receive()
            body_done = not message.get("more_body", False)
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > max_body:
                    # Raising here would surface as an ExceptionGroup through
                    # BaseHTTPMiddleware; a disconnect stops the reader cleanly.
                    too_large = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                # Read the rest of the body (at most max_body) before replying
                # early, e.g. 401 before the body is parsed. Closing with an
                # upload still unread resets the connection, and a proxy in
                # front counts that as a failure of this node. Draining after
                # the reply is too late: the server stops delivering the body.
                while not body_done and not too_large:
                    await capped_receive()
            if too_large:
                return  # the 413 below replaces whatever the app answers
            started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, guarded_send)
        except Exception:
            if not too_large:
                # The 500 that follows is sent outside this middleware.
                while not body_done and not too_large:
                    await capped_receive()
                raise
        if too_large and not started:
            await too_large_response(scope, receive, send)


def _is_usage_read_path(path: str) -> bool:
    return path == "/usage" or path.startswith("/usage/")


def _add_usage_cors_headers(response: Response, origin: str) -> Response:
    response.headers["Access-Control-Allow-Origin"] = origin
    vary = response.headers.get("Vary")
    if vary:
        vary_tokens = [token.strip() for token in vary.split(",") if token.strip()]
        if "Origin" not in vary_tokens:
            vary_tokens.append("Origin")
        response.headers["Vary"] = ", ".join(vary_tokens)
    else:
        response.headers["Vary"] = "Origin"
    return response


@app.middleware("http")
async def usage_read_cors(request: Request, call_next):
    origin = request.headers.get("origin")
    allow_origin = origin is not None and LOCAL_CORS_ORIGIN_RE.fullmatch(origin)
    if not allow_origin or not _is_usage_read_path(request.url.path):
        return await call_next(request)

    if request.method == "OPTIONS":
        requested_method = request.headers.get("access-control-request-method", "")
        if requested_method.upper() == "GET":
            response = Response(status_code=204)
            _add_usage_cors_headers(response, origin)  # type: ignore[arg-type]
            response.headers["Access-Control-Allow-Methods"] = "GET"
            response.headers["Access-Control-Allow-Headers"] = request.headers.get(
                "access-control-request-headers",
                "",
            )
            return response
        return await call_next(request)

    response = await call_next(request)
    if request.method == "GET":
        _add_usage_cors_headers(response, origin)  # type: ignore[arg-type]
    return response


def _model_filter(request: Request, model: str | None) -> str | list[str] | None:
    """Preserve single-value callers while accepting repeated model parameters."""
    values = request.query_params.getlist("model") if request is not None else []
    return values if len(values) > 1 else model


@app.get("/usage")
async def get_usage(
    request: Request,
    limit: int = Query(100, ge=0, le=USAGE_QUERY_LIMIT_MAX),
    offset: int = Query(0, ge=0),
    before: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
    session_id: str | None = None,
    tool_name: str | None = None,
    since: DateParam = None,
    until: DateParam = None,
):
    cursor = None
    if before is not None:
        # Keep timestamps in the signed BIGINT range used by both databases.
        match = re.fullmatch(r"(-?[0-9]+):([^:\s\x00]+)", before)
        if match is None:
            raise HTTPException(status_code=400, detail="Invalid usage cursor")
        try:
            ts = int(match[1])
        except ValueError:
            raise HTTPException(
                status_code=400, detail="Invalid usage cursor"
            ) from None
        if not -(2**63) <= ts < 2**63:
            raise HTTPException(status_code=400, detail="Invalid usage cursor")
        cursor = (ts, match[2])
    user_id = _request_user_id(request)
    return await asyncio.to_thread(
        lambda: enrich_rows(
            fetch_recent_usage(
                user_id=user_id,
                limit=limit,
                offset=offset,
                before=cursor,
                provider=provider,
                model=_model_filter(request, model),
                client_source=client_source,
                device_id=device_id,
                session_id=session_id,
                tool_name=tool_name,
                since=since,
                until=until,
            )
        )
    )


@app.get("/usage/count")
def get_usage_count(
    request: Request,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
    session_id: str | None = None,
    tool_name: str | None = None,
    since: DateParam = None,
    until: DateParam = None,
):
    return {
        "total": count_usage(
            user_id=_request_user_id(request),
            provider=provider,
            model=_model_filter(request, model),
            client_source=client_source,
            device_id=device_id,
            session_id=session_id,
            tool_name=tool_name,
            since=since,
            until=until,
        )
    }


@app.get("/usage/high-watermark")
def usage_high_watermark(request: Request):
    return {"ts": get_usage_high_watermark_ts(user_id=_request_user_id(request))}


@app.get("/usage/sources")
def usage_sources(
    request: Request,
    since: DateParam = None,
    until: DateParam = None,
):
    return distinct_client_sources(
        user_id=_request_user_id(request), since=since, until=until
    )


@app.get("/usage/tools")
def usage_tools(
    request: Request,
    since: DateParam = None,
    until: DateParam = None,
):
    return distinct_tool_names(
        user_id=_request_user_id(request), since=since, until=until
    )


@app.get("/usage/run-summary")
def usage_run_summary(
    request: Request,
    after_ts: int = 0,
    until_ts: int | None = None,
    since: DateParam = None,
    until: DateParam = None,
    client_source: str | None = None,
    device_id: str | None = None,
    session_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    include_rows: bool = False,
):
    return summarize_usage_window(
        user_id=_request_user_id(request),
        after_ts=after_ts,
        until_ts=until_ts,
        since=since,
        until=until,
        client_source=client_source,
        device_id=device_id,
        session_id=session_id,
        provider=provider,
        model=_model_filter(request, model),
        include_rows=include_rows,
    )


@app.get("/usage/summary")
def usage_summary(
    request: Request,
    since: DateParam = None,
    until: DateParam = None,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
):
    return summarize_usage_by_model(
        user_id=_request_user_id(request),
        since=since,
        until=until,
        provider=provider,
        model=_model_filter(request, model),
        client_source=client_source,
        device_id=device_id,
    )


@app.get("/usage/by-source")
def usage_by_source(
    request: Request,
    since: DateParam = None,
    until: DateParam = None,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
):
    return summarize_usage_by_source(
        user_id=_request_user_id(request),
        since=since,
        until=until,
        provider=provider,
        model=_model_filter(request, model),
        client_source=client_source,
        device_id=device_id,
    )


@app.get("/usage/by-tool")
def usage_by_tool(
    request: Request,
    since: DateParam = None,
    until: DateParam = None,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
):
    return summarize_tool_calls(
        user_id=_request_user_id(request),
        since=since,
        until=until,
        provider=provider,
        model=_model_filter(request, model),
        client_source=client_source,
        device_id=device_id,
    )


@app.get("/usage/by-provider")
def usage_by_provider(
    request: Request,
    since: DateParam = None,
    until: DateParam = None,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
):
    return summarize_usage_by_provider(
        user_id=_request_user_id(request),
        since=since,
        until=until,
        provider=provider,
        model=_model_filter(request, model),
        client_source=client_source,
        device_id=device_id,
    )


def _validate_fine_window(granularity: str, since: str | None, until: str | None):
    if granularity != "15m":
        return
    try:
        if since is None:
            raise ValueError
        start = datetime.fromisoformat(since.replace("Z", "+00:00"))
        end = (
            datetime.fromisoformat(until.replace("Z", "+00:00"))
            if until
            else datetime.now(UTC)
        )
        if until and len(until) == 10:
            end += timedelta(days=1, microseconds=-1)
        start = start.replace(tzinfo=UTC) if start.tzinfo is None else start
        end = end.replace(tzinfo=UTC) if end.tzinfo is None else end
        if end < start or end - start > timedelta(hours=48):
            raise ValueError
    except (ValueError, OverflowError):
        raise HTTPException(
            status_code=400,
            detail="15m granularity requires a window of at most 48 hours",
        )


@app.get("/usage/daily")
def usage_daily(
    request: Request,
    since: DateParam = None,
    until: DateParam = None,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
    granularity: Granularity = "day",
    tz_offset: TzOffset = "+00:00",
    tz: Timezone = None,
):
    _validate_fine_window(granularity, since, until)
    return aggregate_usage_by_period(
        user_id=_request_user_id(request),
        since=since,
        until=until,
        provider=provider,
        model=_model_filter(request, model),
        client_source=client_source,
        device_id=device_id,
        granularity=granularity,
        tz_offset=tz_offset,
        tz=tz,
    )


@app.get("/usage/daily-by-dimension")
def usage_daily_by_dimension(
    request: Request,
    dimension: Dimension = "model",
    since: DateParam = None,
    until: DateParam = None,
    provider: str | None = None,
    model: str | None = None,
    client_source: str | None = None,
    device_id: str | None = None,
    granularity: Granularity = "day",
    tz_offset: TzOffset = "+00:00",
    tz: Timezone = None,
):
    _validate_fine_window(granularity, since, until)
    return aggregate_daily_by_dimension(
        user_id=_request_user_id(request),
        dimension=dimension,
        since=since,
        until=until,
        provider=provider,
        model=_model_filter(request, model),
        client_source=client_source,
        device_id=device_id,
        granularity=granularity,
        tz_offset=tz_offset,
        tz=tz,
    )


def _session_query_filters(
    request: Request,
    client_source: str | None = None,
    since: str | None = None,
    until: str | None = None,
    device_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    project: str | None = None,
) -> SessionFilters:
    try:
        return SessionFilters(
            user_id=_request_user_id(request),
            project=project,
            client_source=client_source,
            since=since,
            until=until,
            device_id=device_id,
            provider=provider,
            model=_model_filter(request, model),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _session_list_filters(
    filters: SessionFilters = Depends(_session_query_filters),
    duration_bucket: str | None = None,
    cost_bucket: str | None = None,
) -> SessionFilters:
    try:
        return replace(
            filters, duration_bucket=duration_bucket, cost_bucket=cost_bucket
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get("/sessions")
def get_sessions(
    filters: SessionFilters = Depends(_session_list_filters),
    view: str = "summary",
    sort_by: str = "ended",
    sort_order: str = "desc",
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    if view not in {"summary", "selector"}:
        raise HTTPException(
            status_code=400,
            detail="Invalid view. Must be one of ['summary', 'selector']",
        )
    fetch = fetch_session_selector_rows if view == "selector" else fetch_sessions
    sessions = fetch(
        filters=filters,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
    )
    return {
        "sessions": sessions,
        "total": None if view == "selector" else count_sessions(filters=filters),
    }


@app.get("/sessions/summary")
def get_sessions_summary(filters: SessionFilters = Depends(_session_query_filters)):
    return summarize_sessions(filters=filters)


@app.get("/sessions/distribution")
def get_sessions_distribution(
    filters: SessionFilters = Depends(_session_query_filters),
    granularity: SessionGranularity = "day",
    tz_offset: TzOffset = "+00:00",
    tz: Timezone = None,
):
    try:
        return aggregate_session_distribution(
            filters=filters, granularity=granularity, tz_offset=tz_offset, tz=tz
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get("/sessions/projects")
def get_session_projects(
    filters: SessionFilters = Depends(_session_query_filters),
    granularity: Granularity = "day",
    tz_offset: TzOffset = "+00:00",
    tz: Timezone = None,
):
    try:
        return aggregate_session_projects(
            filters=filters, granularity=granularity, tz_offset=tz_offset, tz=tz
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get("/sessions/projects/detail")
def get_session_project_detail(
    name: str = Query(..., min_length=1, max_length=100),
    filters: SessionFilters = Depends(_session_query_filters),
    granularity: Granularity = "day",
    tz_offset: TzOffset = "+00:00",
):
    try:
        result = session_project_detail(name=name, filters=filters)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if result is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return result


def _device_status_entry(device: Device) -> dict:
    """One device as the GET response entry, tolerating bad JSON."""
    status = _parse_device_status_json(device.status_json)
    return {
        "device_id": device.id,
        "device_name": device.device_name,
        "client_version": client_version((status or {}).get("client_version"))
        or client_version(device.client_version),
        "client_commit": client_commit((status or {}).get("client_commit"))
        or client_commit(device.client_commit),
        "reported_at": device.status_reported_at,
        "status": status,
    }


@app.post("/devices/status", response_model_exclude_none=True)
def post_device_status(
    request: Request,
    report: DeviceStatusReport,
    user: User = Depends(get_current_user),
) -> DeviceStatusResponse:
    """Store the latest status report from a device.

    The caller's device token is the identity; a token that isn't linked to a
    device is rejected.
    """
    auth_token = getattr(request.state, "auth_token", None)
    device_id = auth_token.device_id if auth_token is not None else None
    device = next(
        (row for row in list_user_devices(user.id) if row.id == device_id), None
    )
    if device is None:
        raise HTTPException(status_code=400, detail="device token required")
    # Ignore malformed optional identity metadata at the trust boundary, including
    # in the stored report, while accepting health reports from older clients.
    report.client_version = client_version(report.client_version)
    report.client_commit = client_commit(report.client_commit)
    set_device_status(
        device.id,
        json.dumps(report.model_dump(mode="json"), sort_keys=True),
        client_version=report.client_version,
        client_commit=report.client_commit,
    )
    return DeviceStatusResponse(client=cached_client_versions())


@app.post(
    "/ingest/v1/events",
    status_code=204,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/EventBatch"}
                }
            },
        }
    },
)
async def ingest_events(request: Request):
    """Record a batch of client events. Ingest tokens only."""
    user_id, device_id = await resolve_ingest_request_async(request)
    try:
        report = EventBatch.model_validate(await _read_capped_json(request))
    except (ValueError, RecursionError):
        # Never reflect raw metadata or a hook payload in validation errors.
        raise HTTPException(status_code=422, detail="invalid ingest report") from None
    await asyncio.to_thread(
        publish,
        user_id,
        [
            {
                "kind": "client_event",
                "device_id": device_id,
                "event": event.model_dump(mode="json"),
            }
            for event in report.events
        ],
    )
    return Response(status_code=204)


@app.post(
    "/ingest/v1/usage",
    status_code=204,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/UsageReport"}
                }
            },
        }
    },
)
async def ingest_usage(request: Request):
    """Record one client-proxy usage report. Ingest tokens only: no cookie,
    bearer or loopback-owner fallback. The server prices; the client sends
    metadata only."""
    user_id, device_id = await resolve_ingest_request_async(request)
    try:
        report = UsageReport.model_validate(await _read_capped_json(request))
    except (ValueError, RecursionError):
        # JSON, UTF-8 and pydantic errors are ValueErrors; deep nesting recurses.
        raise HTTPException(status_code=422, detail="invalid usage report") from None
    fields = report.model_dump(exclude={"tool_calls", "base_url"})
    if fields["cache_creation_1h_tokens"] is None:
        del fields["cache_creation_1h_tokens"]
    if fields["effort"] is None:
        # Omit absent effort for old consumers. Reports with effort still need
        # consumers that accept it or tolerate unknown optional fields.
        del fields["effort"]
    if fields["ts"] is None:
        fields["ts"] = time.time_ns() // 1000
    # Host only, never a private one, whatever an older client sends; a
    # `custom` provider with a private host is `local`, as new clients send.
    host = base_url_host(report.base_url)
    if reported_private_host(host):
        host = None
        if fields["provider"] == CUSTOM:
            fields["provider"] = LOCAL
    elif not valid_host(host):
        host = None
    fields.update(
        base_url=f"https://{host}" if host else None,
        base_url_provider=report.provider,
        base_url_source="proxy_config",
        tool_calls=[(tc.tool_use_id, tc.tool_name) for tc in report.tool_calls],
    )
    await asyncio.to_thread(
        publish, user_id, [{"kind": "usage", "device_id": device_id, "fields": fields}]
    )
    return Response(status_code=204)


@app.get("/devices/status")
def get_devices_status(user: User = Depends(get_current_user)):
    """Latest report per device, for the caller's devices only."""
    entries = [
        _device_status_entry(device)
        for device in list_user_devices(user.id)
        if device.status_json is not None
    ]
    entries.sort(key=lambda entry: entry["reported_at"], reverse=True)
    return {"devices": entries}


# Explicit tombstones keep retired API paths out of the dashboard mount.
RETIRED_EVALUATION_PATHS = (
    "/evaluation-jobs",
    "/evaluation-jobs/{path:path}",
    "/sessions/{session_id}/evaluation",
    "/sessions/{session_id}/evaluation-jobs",
    "/sessions/{session_id}/evaluate-with-llm",
    "/sessions/daily-effectiveness",
    "/model-effectiveness",
    "/config/evaluation",
    "/poll/{path:path}",
    "/local/poll/{path:path}",
    "/local/evaluation-jobs",
    "/local/evaluation-jobs/{path:path}",
    "/local/sessions/{session_id}/evaluation",
    "/local/sessions/{session_id}/evaluation-jobs",
    "/local/sessions/{session_id}/evaluate-with-llm",
)


def retired_evaluation_route():
    raise HTTPException(status_code=404, detail="Not Found")


for _path in RETIRED_EVALUATION_PATHS:
    app.add_api_route(
        _path,
        retired_evaluation_route,
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        include_in_schema=False,
    )


@app.get("/usage/{usage_id}/tool-calls")
def get_usage_tool_calls(request: Request, usage_id: str):
    return fetch_tool_calls(usage_id=usage_id, user_id=_request_user_id(request))


@app.get("/sessions/{session_id:path}/context")
def get_session_context(request: Request, session_id: str):
    return aggregate_session_context(session_id, _request_user_id(request))


def _pricing_entry(resolved_cost) -> dict:
    cost = resolved_cost.cost
    return {
        "input": cost.input,
        "output": cost.output,
        "cache_read": cost.cache_read,
        "cache_write": cost.cache_write,
        "tiers": [
            {
                "min_tokens": tier.min_tokens,
                "max_tokens": tier.max_tokens,
                "input": tier.input,
                "output": tier.output,
                "cache_read": tier.cache_read,
                "cache_write": tier.cache_write,
            }
            for tier in cost.tiers
        ],
        "time_rates": [
            {
                "days": sorted(rate.days) if rate.days is not None else None,
                "start_minute": rate.start_minute,
                "end_minute": rate.end_minute,
                "input": rate.cost.input,
                "output": rate.cost.output,
                "cache_read": rate.cost.cache_read,
                "cache_write": rate.cost.cache_write,
            }
            for rate in cost.time_rates
        ],
        "source": resolved_cost.source,
    }


def _fetch_live_sources(config_snapshot):
    """Fetch configured sources with normal TTLs unless auto_fetch is disabled."""
    from src.pricing.sources.registry import fetch_sources

    if not config_snapshot.get("pricing", {}).get("auto_fetch", True):
        return []
    return fetch_sources(config_snapshot)


async def _resolve_live_cost_maps(force=False):
    """Resolve local maps for pricing reads; manual repricing refreshes live maps.

    Returns ``(resolved, model_costs, model_cost_sources)``.
    """
    from src.pricing.maps import (
        MAPS_LOCK,
        MODEL_COST_SOURCES,
        MODEL_COSTS,
        resolve_all_costs,
    )
    from src.pricing.refresh import refresh_live_maps

    with _config_lock:
        config_snapshot = dict(CONFIG)
    if force:
        await asyncio.to_thread(
            refresh_live_maps, config_snapshot, force=True, manual=True
        )
        with MAPS_LOCK:
            model_costs = dict(MODEL_COSTS)
            model_cost_sources = dict(MODEL_COST_SOURCES)
        resolved = {
            key: ResolvedCost(cost=cost, source=model_cost_sources[key])
            for key, cost in model_costs.items()
        }
    else:
        resolved = resolve_all_costs(
            config_snapshot,
            await asyncio.to_thread(_fetch_live_sources, config_snapshot),
        )
        model_costs = {key: rc.cost for key, rc in resolved.items()}
        model_cost_sources = {key: rc.source for key, rc in resolved.items()}
    return resolved, model_costs, model_cost_sources


# Listing order: the caller's overrides, server config, then the fetched
# sources in resolution priority; anything else sorts after, by name.
_PRICING_SOURCE_ORDER = ("user", "server", "openrouter", "litellm")


@app.get("/pricing")
async def get_pricing(
    request: Request,
    source: str = Query("", description="comma-separated sources; empty = all"),
    q: str = "",
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """One page of models with resolved pricing, the caller's own overrides on
    top (source "user"; ``override`` names the stored override that priced
    the row, which a Reset must delete). ``counts`` covers every source
    matching ``q``; ``total`` is the match count for ``source`` + ``q``."""
    overrides = await asyncio.to_thread(
        load_model_price_overrides, user_id=_request_user_id(request)
    )
    resolved, _costs, _sources = await _resolve_live_cost_maps()
    override_sources = dict.fromkeys(overrides, "user")
    entries: dict[str, ResolvedCost] = {}
    override_of: dict[str, str] = {}
    for key, rc in resolved.items():
        # Same segment matching as record time, so e.g. an override for
        # "proxy/zen/gpt-4o" shows on "gpt-4o" too.
        # ponytail: rebuilds the tiny override segment index per key; hoist
        # it if users ever carry thousands of overrides.
        match = (
            resolve_cost_match(key, overrides, override_sources) if overrides else None
        )
        if match is None:
            entries[key] = rc
        else:
            entries[key] = ResolvedCost(cost=match.cost, source="user")
            override_of[key] = match.key
    for key, cost in overrides.items():
        entries[key] = ResolvedCost(cost=cost, source="user")
        override_of[key] = key

    needle = q.strip().lower()
    wanted = {s for s in source.split(",") if s}
    counts: dict[str, int] = {}
    matched = []
    for key, rc in entries.items():
        if needle and needle not in key.lower():
            continue
        counts[rc.source] = counts.get(rc.source, 0) + 1
        if not wanted or rc.source in wanted:
            matched.append((key, rc))
    order = {name: i for i, name in enumerate(_PRICING_SOURCE_ORDER)}
    matched.sort(
        key=lambda kv: (order.get(kv[1].source, len(order)), kv[1].source, kv[0])
    )
    return {
        "models": [
            {"name": key, **_pricing_entry(rc), "override": override_of.get(key)}
            for key, rc in matched[offset : offset + limit]
        ],
        "total": len(matched),
        "counts": counts,
    }


Price = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]


class ModelPriceUpdate(BaseModel):
    input: Price
    output: Price
    cache_read: Price | None = None
    cache_write: Price | None = None


def _override_model(model: str) -> str:
    model = normalize_model_name(model)
    if not model:
        raise HTTPException(status_code=422, detail="model must not be empty")
    return model


# Registered before /pricing/{model:path}, which would otherwise swallow it.
@app.get("/pricing/overrides")
def get_pricing_overrides(request: Request):
    return list_model_prices(user_id=_request_user_id(request))


@app.put("/pricing/overrides/{model:path}")
def put_pricing_override(request: Request, model: str, body: ModelPriceUpdate):
    return upsert_model_price(
        user_id=_request_user_id(request),
        model=_override_model(model),
        **body.model_dump(),
    )


@app.delete("/pricing/overrides/{model:path}", status_code=204)
def delete_pricing_override(request: Request, model: str):
    if not delete_model_price(
        user_id=_request_user_id(request), model=_override_model(model)
    ):
        raise HTTPException(status_code=404, detail="override not found")
    return Response(status_code=204)


@app.get("/pricing/{model:path}")
async def get_model_pricing(request: Request, model: str):
    """Return resolved pricing for a single model.

    Follows the same resolution used at record time: the caller's overrides
    first, then config overrides, then the configured price sources (in
    priority order), with a containing-name fallback when no exact match exists.
    """
    model = normalize_model_name(model)
    if not model:
        raise HTTPException(status_code=422, detail="model must not be empty")

    overrides = await asyncio.to_thread(
        load_model_price_overrides, user_id=_request_user_id(request)
    )
    match = resolve_cost_match(model, overrides, dict.fromkeys(overrides, "user"))
    if match is not None:
        return {
            "model": match.key,
            "resolved": True,
            **_pricing_entry(ResolvedCost(cost=match.cost, source="user")),
        }

    resolved, model_costs, model_cost_sources = await _resolve_live_cost_maps()
    match = resolve_cost_match(model, model_costs, model_cost_sources)
    if match is None:
        return {
            "model": model,
            "resolved": False,
            "source": None,
            "input": 0.0,
            "output": 0.0,
            "cache_read": 0.0,
            "cache_write": None,
            "tiers": [],
        }

    return {
        "model": match.key,
        "resolved": True,
        **_pricing_entry(resolved[match.key]),
    }


@app.post("/usage/{usage_id}/recalculate-cost")
async def recalculate_usage_cost_route(request: Request, usage_id: str):
    """Recompute one usage row's cost against current pricing.

    Uses the same live-resolved pricing snapshot as /pricing/{model} (config
    overrides + freshest source data), not the periodically-refreshed
    record-time cache. Skips (leaves the row untouched) when the row's
    model no longer resolves against current pricing, rather than
    overwriting with a zeroed fallback cost.
    """
    user_id = _request_user_id(request)
    _resolved, model_costs, model_cost_sources = await _resolve_live_cost_maps(
        force=True
    )

    result = recalculate_usage_cost(
        usage_id,
        user_id=user_id,
        model_costs=model_costs,
        model_cost_sources=model_cost_sources,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="usage row not found")
    if result.skipped or result.old_costs is None or result.new_costs is None:
        return {"skipped": True, "reason": result.reason}

    return {
        "skipped": False,
        "old_costs": {k: float(v) for k, v in result.old_costs.items()},
        "new_costs": {k: float(v) for k, v in result.new_costs.items()},
        "price_snapshot_id": result.price_snapshot_id,
        "cost_estimated": result.price_snapshot_id is None,
        "pricing": result.pricing,
    }


@app.post("/usage/reprice")
async def reprice_estimated_usage(
    request: Request,
    provider: str | None = None,
    model: str | None = None,
    since: DateParam = None,
    until: DateParam = None,
):
    """Reprice the caller's estimated (unbound) usage rows against current
    pricing, honoring the caller's overrides.

    Recomputes stored costs, session/daily rollups, and the snapshot binding for
    every row with no ``price_snapshot_id``, optionally filtered by
    provider/model/date range. ``model`` selects the
    rows a price keyed by that name would match (full name or last segment). Rows whose
    model no longer resolves are left untouched and reported as
    skipped. Bulk work runs in a worker thread; an unfiltered run over a large
    history can take a while.
    """
    user_id = _request_user_id(request)
    _resolved, model_costs, model_cost_sources = await _resolve_live_cost_maps(
        force=True
    )

    return await asyncio.to_thread(
        reprice_estimated_rows,
        user_id=user_id,
        provider=provider,
        model=model,
        since=since,
        until=until,
        model_costs=model_costs,
        model_cost_sources=model_cost_sources,
    )


def _installer_server_url(server_url: str | None = None) -> str | None:
    """The API origin a served installer is preset to, or None when it cannot
    serve one (no host, or plain HTTP off localhost)."""
    server_url = (
        server_url if server_url is not None else resolve_server_urls(CONFIG)["api_url"]
    )
    try:
        parsed = urlsplit(server_url)
        _ = parsed.port
        valid = (
            bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
            and not any(char.isspace() for char in server_url)
            and (
                parsed.scheme == "https"
                or (
                    parsed.scheme == "http"
                    and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        )
    except ValueError:
        valid = False
    return server_url if valid else None


@app.get("/version")
async def version():
    """Return API version information."""
    urls = resolve_server_urls(CONFIG)
    server_url = _installer_server_url(urls["api_url"])
    return {
        "name": app.title,
        "version": get_version(),
        "commit": await asyncio.to_thread(get_commit),
        "protocol_min": MIN_SUPPORTED_GENERATION,
        "protocol_max": MAX_SUPPORTED_GENERATION,
        # Where clients should point agents. A property of this server's own
        # config, and not a secret: ingesting still needs a token.
        "otlp_logs_endpoint": f"{urls['otlp_url']}/v1/logs",
        # What the empty dashboard tells a new user to install the client with.
        "server_url": server_url,
        "installer_available": server_url is not None,
    }


@app.get("/install.sh")
async def hosted_installer():
    """Publish the installer preset to this server: it installs the client."""
    server_url = _installer_server_url()
    if server_url is None:
        raise HTTPException(
            503, "configure an HTTPS API origin before client installation"
        )
    installer_path = Path(__file__).resolve().parent.parent / "install.sh"
    script = installer_path.read_text(encoding="utf-8")
    script = script.replace("__TOKENAGE_SERVER_URL__", shlex.quote(server_url))
    script = script.replace("__TOKENAGE_INSTALL_COMMIT__", shlex.quote(""))
    return Response(script, media_type="text/x-shellscript")


# Serve built frontend if available (must come after all API routes)
_frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
_index_html = _frontend_dist / "index.html"
_SPA_SERVED = _frontend_dist.is_dir()

# SPA pages whose path is also an API route. The browser opening the page
# gets index.html; fetches and CLI calls to the same path still get the API.
_SPA_API_SHARED_PAGES = ("/sessions",)


def _is_page_navigation(request: Request) -> bool:
    """A browser navigation: Sec-Fetch-Mode, or (without it) Accept that leads with HTML."""
    mode = request.headers.get("sec-fetch-mode")
    if mode is not None:
        return mode == "navigate"
    accept = request.headers.get("accept", "")
    media, *params = accept.split(",", 1)[0].lower().split(";")

    def zero_quality(param: str) -> bool:
        name, separator, value = param.strip().partition("=")
        if (
            name != "q"
            or not separator
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]*)?", value)
        ):
            return False
        return float(value) == 0

    return media.strip() == "text/html" and not any(zero_quality(p) for p in params)


def _serves_spa_page(request: Request) -> bool:
    """Whether the SPA catch-all serves index.html for a shared page path.

    The auth gate lets these through: index.html is public, and the request
    never reaches the API route it shares a path with."""
    return (
        _SPA_SERVED
        and request.method == "GET"
        and request.url.path in _SPA_API_SHARED_PAGES
        and _is_page_navigation(request)
        and _index_html.is_file()
    )


class SPACatchAllMiddleware(BaseHTTPMiddleware):
    """Rewrite non-API, non-file requests to /index.html for SPA routing."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        requested = path.lstrip("/")
        serving_index = path == "/index.html"
        shared_page = path in _SPA_API_SHARED_PAGES
        if request.scope.get("spa_shared_page", False) or (
            request.method in ("GET", "HEAD")
            and _index_html.is_file()
            and not any(path.startswith(p) for p in _SPA_API_PREFIXES)
            and not Path(requested).suffix
            and not (_frontend_dist / requested).is_file()
        ):
            request.scope["path"] = "/index.html"
            serving_index = True
        response = await call_next(request)
        if shared_page:
            # Same URL, page or JSON by request headers: keep caches apart.
            response.headers["Vary"] = ", ".join(
                v for v in (response.headers.get("Vary"), "Accept, Sec-Fetch-Mode") if v
            )
        if serving_index:
            # index.html references content-hashed asset filenames that
            # change every build; it must always revalidate (cheap, via
            # the ETag/Last-Modified StaticFiles already sets) so a stale
            # cached copy never keeps pointing at a deleted JS/CSS bundle.
            response.headers["Cache-Control"] = "no-cache"
        return response


if _SPA_SERVED:
    app.add_middleware(SPACatchAllMiddleware)
    app.mount(
        "/", StaticFiles(directory=str(_frontend_dist), html=True), name="frontend"
    )

# Registered last so the auth gate runs first (outermost): it must see the
# original request path, before the SPA catch-all rewrites it.
app.add_middleware(AuthGateMiddleware)
app.add_middleware(BodySizeLimitMiddleware)

# Keep this outermost: metrics sockets never enter auth, APIs or the SPA.
configure_metrics(CONFIG["metrics"]["enabled"])
app.add_middleware(
    MetricsMiddleware,
    enabled=CONFIG["metrics"]["enabled"],
    port=CONFIG["metrics"]["port"],
    host=CONFIG["metrics"]["host"],
    allowed_hosts=CONFIG["metrics"]["allowed_hosts"],
)


def _assert_api_routes_classified() -> None:
    """Fail loudly at import time if a route isn't covered by the auth-gate
    classification (`_SPA_API_PREFIXES` / `AUTH_GATE_EXTRA_GATED_PATHS`).

    `_is_public_path` treats anything that doesn't match `_SPA_API_PREFIXES`
    as public by default (it's meant for static/SPA paths). A new API route
    added without updating that list would silently fall into "public"
    instead of "gated" — this turns that into an import-time crash instead
    of a silent auth bypass.
    """
    unclassified = [
        route.path
        for route in app.routes
        if isinstance(route, APIRoute)
        and not any(route.path.startswith(prefix) for prefix in _SPA_API_PREFIXES)
        and route.path not in AUTH_GATE_EXTRA_GATED_PATHS
    ]
    if unclassified:
        raise RuntimeError(
            "Routes not covered by _SPA_API_PREFIXES/AUTH_GATE_EXTRA_GATED_PATHS "
            f"(would be served without an auth check when auth is enabled): "
            f"{unclassified}"
        )


_assert_api_routes_classified()


if __name__ == "__main__":
    import uvicorn

    port = CONFIG["server"]["api_port"]
    uvicorn.run(app, host=CONFIG["server"]["host"], port=port)
