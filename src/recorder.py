"""Unified usage recording pipeline.

Both proxy and OTLP paths converge here for cost calculation, base URL
resolution, Usage construction, and persistence.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import metrics
from .database.base_url import resolve_base_url_id
from .database.errors import TRANSIENT_DB_ERRORS
from .database.model_prices import load_model_price_overrides
from .database.models import ToolCall, Usage
from .database.usage import log_usage, merge_duplicate_usage
from .pricing.costs import ResolvedPricing, calculate_costs, resolve_pricing
from .pricing.snapshots import ensure_price_snapshot
from .utils import (
    micros_to_secs,
    normalize_model_name,
    normalize_provider_name,
    normalize_tool_name,
)

log = logging.getLogger(__name__)


def record_usage(
    *,
    ts: int | None = None,
    provider: str,
    model: str,
    user_id: str,
    device_id: str,
    client_source: str | None = None,
    session_id: str | None = None,
    endpoint: str,
    prompt_tokens: int | None = None,
    prompt_length: int | None = None,
    completion_tokens: int | None = None,
    cached_tokens: int | None = None,
    cache_creation_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    tool_tokens: int | None = None,
    total_tokens: int | None = None,
    latency_ms: int | None = None,
    ttft_ms: int | None = None,
    status: int | None = None,
    base_url: str | None = None,
    base_url_provider: str | None = None,
    base_url_source: str | None = None,
    effort: str | None = None,
    tool_calls: Sequence[tuple[str, str]] = (),
    idempotency_key: str | None = None,
    return_on_repeat: bool = False,
    session: Session,
) -> Usage | None:
    """Record a single LLM usage event. Returns the Usage object, or None if skipped.

    *tool_calls* are ``(tool_use_id, tool_name)`` pairs reported with the usage
    itself (the proxy path); they are stored with the row in one transaction.
    Callers that learn about tool calls later use ``record_tool_call``.

    A repeated OTLP event returns None so callers skip tools and follow-up work,
    unless *return_on_repeat* is set: then the existing row comes back, still
    without inserting anything, so a caller can republish its correlation. Only
    the claude ``api_request`` path sets it; a replay must never re-attach
    buffered tools to an older row.

    *idempotency_key* makes the usage row's primary key deterministic for a
    producer that has a stable per-event identity (agy's ``message.id``), so a
    replay is deduplicated exactly and distinct events with identical token
    counts never collapse into one another.
    """
    # Skip if successful and no token counts are available (None or zero).
    if status == 200 and not (
        prompt_tokens or completion_tokens or cached_tokens or total_tokens
    ):
        return None

    provider = normalize_provider_name(provider)
    model = normalize_model_name(model)
    usage_ts = ts if ts is not None else time.time_ns() // 1000
    usage_id = (
        str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{user_id}\0{device_id}\0{session_id}\0{idempotency_key}",
            )
        )
        if idempotency_key is not None
        else None
    )

    if usage_id is not None:
        # The key is the identity: a replay maps to the same row even when its
        # fallback timestamp changed, and two distinct steps never share one.
        if session.get(Usage, usage_id) is not None:
            return None
    else:
        # Repeated OTLP events are dropped without follow-up work.
        # Proxy and OTLP are independent collection paths for the same agent;
        # either can land first, so check for a same-shaped row already recorded
        # by the other path, enrich it, and return it instead of inserting a
        # duplicate (the caller can still attach tool calls to its id).
        match = merge_duplicate_usage(
            client_source=client_source,
            is_otlp=(endpoint == "otlp"),
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            total_tokens=total_tokens,
            cache_creation_tokens=cache_creation_tokens,
            reasoning_tokens=reasoning_tokens,
            tool_tokens=tool_tokens,
            latency_ms=latency_ms,
            status=status,
            ts=usage_ts,
            session_id=session_id,
            effort=effort,
            user_id=user_id,
            device_id=device_id,
            session=session,
        )
        if match is not None:
            duplicate, repeated = match
            if repeated:
                # The row is already recorded. Hand it back only to a caller that
                # asked for it, so it can republish its correlation; nothing is
                # inserted, and a redelivered event's own tool_calls stay unapplied.
                return duplicate if return_on_repeat else None
            for tool_use_id, tool_name in tool_calls:
                record_tool_call(
                    tool_use_id=tool_use_id,
                    usage_id=duplicate.id,
                    tool_name=tool_name,
                    user_id=user_id,
                    client_source=client_source,
                    ts=duplicate.ts // 1000,  # ToolCall.ts is milliseconds
                    session=session,
                )
            return duplicate

    # ponytail: one overrides query per recorded row; cache per user if it shows up.
    overrides = load_model_price_overrides(user_id=user_id, session=session)
    resolved = resolve_pricing(model, usage_ts, overrides=overrides, user_id=user_id)
    costs = calculate_costs(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=cache_creation_tokens,
        model=model,
        model_cost=resolved.cost,
    )
    base_url_id = resolve_base_url_id(
        base_url=base_url,
        session=session,
        provider_name=base_url_provider or provider,
        source=base_url_source,
    )

    # Snapshot the pricing that was in effect so the row's cost split can be
    # recomputed exactly later. Best-effort: a snapshot failure must never turn
    # a persisted usage row into a failed request.
    snapshot_id = _record_price_snapshot(resolved, model, usage_ts, session)

    usage = Usage(
        **({"id": usage_id} if usage_id is not None else {}),
        ts=usage_ts,
        provider=provider,
        model=model,
        user_id=user_id,
        device_id=device_id,
        client_source=client_source,
        session_id=session_id,
        endpoint=endpoint,
        prompt_tokens=prompt_tokens,
        prompt_length=prompt_length or 0,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=cache_creation_tokens,
        reasoning_tokens=reasoning_tokens,
        tool_tokens=tool_tokens,
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        ttft_ms=ttft_ms,
        status=status,
        effort=effort,
        base_url_id=base_url_id,
        price_snapshot_id=snapshot_id,
        **costs,
    )
    if usage_id is None:
        _persist_usage(usage, tool_calls, user_id, client_source, usage_ts, session)
    else:
        try:
            with session.begin_nested():
                _persist_usage(
                    usage, tool_calls, user_id, client_source, usage_ts, session
                )
        except IntegrityError:
            # A concurrent replay of the same event won the primary-key insert.
            return None
    metrics.stage_usage(session, client_source)
    return usage


def _persist_usage(
    usage: Usage,
    tool_calls: Sequence[tuple[str, str]],
    user_id: str,
    client_source: str | None,
    usage_ts: int,
    session: Session,
) -> None:
    log_usage(
        usage,
        session=session,
        tool_calls=[
            {
                "tool_use_id": tool_use_id,
                "user_id": user_id,
                "tool_name": normalize_tool_name(tool_name),
                "client_source": client_source,
                "ts": usage_ts // 1000,  # ToolCall.ts is milliseconds
            }
            for tool_use_id, tool_name in tool_calls
        ],
    )


def _record_price_snapshot(
    resolved: ResolvedPricing,
    model: str,
    usage_ts: int,
    session: Session,
) -> int | None:
    """Persist the exact rates used for this row, returning the snapshot id."""
    if resolved.match is None:
        return None
    date = datetime.fromtimestamp(micros_to_secs(usage_ts), tz=UTC).strftime("%Y-%m-%d")
    try:
        with session.begin_nested():
            return ensure_price_snapshot(
                date=date,
                model=model,
                source=resolved.source or "unknown",
                cost=resolved.cost,
                session=session,
            )
    except TRANSIENT_DB_ERRORS:
        raise
    except Exception as exc:
        log.warning("Failed to record price snapshot error=%s", type(exc).__name__)
        return None


def update_tool_call_duration(
    *,
    tool_use_id: str,
    user_id: str,
    client_source: str,
    duration_ms: int,
    session: Session,
) -> None:
    """Update the duration on an already-recorded tool call, if it exists."""
    session.execute(
        update(ToolCall)
        .where(
            ToolCall.tool_use_id == tool_use_id,
            ToolCall.user_id == user_id,
            ToolCall.client_source == client_source,
        )
        .values(duration_ms=duration_ms)
    )
    session.flush()


def record_tool_call(
    *,
    tool_use_id: str,
    usage_id: str | None = None,
    session_id: str | None = None,
    tool_name: str,
    user_id: str,
    client_source: str | None = None,
    duration_ms: int | None = None,
    ts: int,
    session: Session,
) -> None:
    """Record a tool call and update session tool_calls_json.

    A call that is already recorded is enriched, never duplicated: the proxy and
    the OTLP collector report the same call with different amounts of data, so a
    NULL column is filled from what the other path knew. A row owned by another
    user is left alone, and a value is never replaced by NULL.
    """
    normalized_tool_name = normalize_tool_name(tool_name)
    if _enrich_tool_call(
        session,
        tool_use_id=tool_use_id,
        user_id=user_id,
        usage_id=usage_id,
        session_id=session_id,
        duration_ms=duration_ms,
    ):
        return
    tc = ToolCall(
        tool_use_id=tool_use_id,
        user_id=user_id,
        usage_id=usage_id,
        session_id=session_id,
        tool_name=normalized_tool_name,
        client_source=client_source,
        duration_ms=duration_ms,
        ts=ts,
    )
    try:
        with session.begin_nested():
            session.add(tc)
            session.flush()
    except IntegrityError:
        # A concurrent writer won the primary key: enrich the row it wrote, so
        # neither path loses what only it knew.
        _enrich_tool_call(
            session,
            tool_use_id=tool_use_id,
            user_id=user_id,
            usage_id=usage_id,
            session_id=session_id,
            duration_ms=duration_ms,
        )
        return
    from .database.sessions import upsert_session_from_tool_call

    upsert_session_from_tool_call(tc, session=session)


def _enrich_tool_call(
    session: Session,
    *,
    tool_use_id: str,
    user_id: str,
    usage_id: str | None,
    session_id: str | None,
    duration_ms: int | None,
) -> bool:
    """Fill this user's NULL columns on an already-recorded tool call.

    Returns whether the row already existed. The session is counted exactly once,
    on the ``session_id`` NULL -> value transition, so a redelivery that only
    repeats the same values cannot count the tool twice.
    """
    existing = session.get(ToolCall, tool_use_id)
    if existing is None:
        return False
    if existing.user_id != user_id:
        return True  # another user's id; never touch it
    session_linked = existing.session_id is None and session_id is not None
    changed = False
    if usage_id is not None and existing.usage_id is None:
        existing.usage_id = usage_id
        changed = True
    if session_id is not None and existing.session_id is None:
        existing.session_id = session_id
        changed = True
    if duration_ms is not None and existing.duration_ms is None:
        existing.duration_ms = duration_ms
        changed = True
    if changed:
        session.flush()
    if session_linked:
        from .database.sessions import upsert_session_from_tool_call

        upsert_session_from_tool_call(existing, session=session)
    return True
