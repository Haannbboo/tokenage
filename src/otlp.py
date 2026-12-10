import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy.orm import Session

from protocol.provider import (
    CUSTOM,
    HOST_ATTRIBUTE,
    HOST_HEADER,
    LOCAL,
    PROVIDER_ATTRIBUTE,
    PROVIDER_HEADER,
    ip_literal,
    is_private_host,
    reported_private_host,
    valid_host,
    valid_provider,
)
from protocol.usage_report import normalize_effort
from src.config.app import CONFIG

from .database import init_db
from .ingest_queue import (
    TRANSIENT_DB_ERRORS,
    IngestQueueFull,
    consumer_lifespan,
    publish,
    queue_full_response,
    store_unavailable_response,
)
from .provider_parser import (
    CLAUDE_CUSTOM_BASE_URL,
    CODEX_PROVIDER_NAME,
    provider_metadata,
)
from .ratelimit import resolve_ingest_request_async
from .recorder import (
    link_tool_call,
    record_tool_call,
    record_usage,
    update_tool_call_duration,
)
from .shared_state import SharedMapping
from .utils import scoped_id

log = logging.getLogger(__name__)
CLAUDE_EVENT = "claude_code.api_request"
CODEX_EVENT = "codex.sse_event"
CODEX_API_REQUEST_EVENT = "codex.api_request"
OPENCODE_EVENT = "opencode.message_completed"
KILO_EVENT = "kilo.message_completed"
AGY_EVENT = "agy.invocation_completed"
AGY_TOOL_DECISION_EVENT = "agy.tool_decision"
AGY_MAX_BUFFERED_TOOLS = 100
AGY_MAX_ID_LEN = 256
_AGY_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:@+\-]{1,128}")  # Matches the client hook.
MCODE_EVENT = "mcode.message_completed"
MCODE_TOOL_DECISION_EVENT = "mcode.tool_decision"
_MCODE_MODEL = re.compile(r"[A-Za-z0-9_.:@+/\-]{1,128}")  # Matches the client hook.
CODEX_SERVICE_NAMES = {"codex_cli_rs", "codex_exec", "codex-app-server"}
KILO_SERVICE_NAMES = {"kilo"}
AGY_SERVICE_NAMES = {"agy"}
MCODE_SERVICE_NAMES = {"mcode"}
RETIRED_SERVICE_NAMES = {"gemini-cli"}

# State cache for merging Codex events: conversation key -> {duration_ms, ttft_ms, start_ms}
# `start_ms` comes from codex.websocket_request (the send time of a sampling
# request); `duration_ms` from codex.api_request in HTTP mode, where it is the
# request's own duration. response.completed turns whichever is present into a
# per-request latency.
codex_state = SharedMapping("otlp:codex")
# Codex's own provider_name from codex.conversation_starts, per conversation:
# the cross-check for a stale x-tokenage-provider header.
# ponytail: a fixed 6 h TTL, capped; a longer conversation, or one evicted by
# the cap, loses the cross-check (the header is trusted). Refresh on
# response.completed if that matters.
_codex_provider_names = SharedMapping(
    "otlp:codex-provider-name", ttl=6 * 3600, cap=100_000
)

# Tool-name buffers: keyed by correlation ID, values are lists of {tool_name, tool_use_id, ts}
_claude_tool_buffer = SharedMapping("otlp:claude-tools")
_codex_tool_buffer = SharedMapping("otlp:codex-tools")
_opencode_tool_buffer = SharedMapping("otlp:opencode-tools")  # keyed by message.id
_agy_tool_buffer = SharedMapping(
    "otlp:agy-tools"
)  # keyed by user, device, session and message
_mcode_tool_buffer = SharedMapping("otlp:mcode-tools")  # keyed like agy's

# Most recent Claude usage row per prompt.id: prompt_key -> (usage_id, session_id, ts_us).
# The full event time (µs), so two requests ending in the same millisecond keep their order.
# Claude's prompt.id spans a whole user turn, so this lets a trailing tool_result
# attach to the request that produced it instead of the next one.
#
# It is written by the api_request, before the tool buffer is written by the
# tool_decision, and the buffer's TTL is refreshed by every later decision of the
# turn: with a shared TTL the usage mapping always expired first, and a tool that
# waited for the user (a permission prompt, a slow build) lost its link while its
# decision was still buffered. Outlive the buffer instead.
CLAUDE_LAST_USAGE_TTL_SECONDS = 3600
_claude_last_usage = SharedMapping(
    "otlp:claude-last-usage", ttl=CLAUDE_LAST_USAGE_TTL_SECONDS
)
# Fallback window when a usage row has no known latency, used to tell a
# just-decided tool (still awaiting its result) from a result-less stale one.
CLAUDE_TOOL_FLUSH_GRACE_MS = 2000

# Claude Code 2.1.310+ puts the producing request's ``request_id`` on its
# tool_decision and tool_result events, so the prompt.id + timing correlation
# above is only the fallback for older clients. With request_id the link is
# exact in any arrival order: the api_request is logged only when its stream
# ends, after tools that started (or even finished) while it was streaming.
#
# Scoped request_id -> (usage_id, session_id), published by the api_request. A
# tool event that finds it is written linked at once; it outlives the slowest
# tool (an Agent tool's result comes after its whole sub-agent run).
_claude_usage_by_request = SharedMapping(
    "otlp:claude-request-usage", ttl=CLAUDE_LAST_USAGE_TTL_SECONDS
)
# Scoped request_id -> scoped tool_use_ids written unlinked before the request's
# api_request arrived. The api_request links exactly these rows. Each row is
# already recorded, so a request that never logs an api_request (aborted,
# refused) leaves its tools recorded and unlinked, and nothing needs a sweep.
_claude_request_tools = SharedMapping(
    "otlp:claude-request-tools", ttl=CLAUDE_LAST_USAGE_TTL_SECONDS
)
# Usage id -> the scoped request_id it was published for. The same-shape OTLP
# dedup can hand a different request an existing row (identical tokens, latency
# and status within its window): that row is not the other request's, so it is
# neither published under it nor linked to its tools.
_claude_request_by_usage = SharedMapping(
    "otlp:claude-usage-request", ttl=CLAUDE_LAST_USAGE_TTL_SECONDS
)
# Bounds one request's remembered tools, and so the api_request's linking loop.
# A tool past it (or with an over-long id) is still recorded, just left unlinked.
CLAUDE_MAX_REQUEST_TOOLS = 256


def _fallback_tool_use_id() -> str:
    # ponytail: random id when the provider omits one, so distinct calls
    # never collide on the empty-string PK. Doesn't cover providers that
    # emit real but non-globally-unique ids (e.g. some self-hosted gateways).
    return f"generated:{uuid.uuid4().hex}"


def _claude_prompt_id(attrs: list) -> str | None:
    """Claude's turn id, under either spelling the client may send."""
    return _attr(attrs, "prompt.id") or _attr(attrs, "prompt_id")


def _claude_prompt_key(attrs: list, user_id: str) -> str | None:
    prompt_id = _claude_prompt_id(attrs)
    return scoped_id(prompt_id, user_id) if prompt_id else None


def _claude_request_key(attrs: list, user_id: str) -> str | None:
    request_id = _attr(attrs, "request_id")
    if isinstance(request_id, str) and 0 < len(request_id) <= AGY_MAX_ID_LEN:
        return scoped_id(request_id, user_id)
    return None


def _record_claude_tool_by_request(
    request_key: str,
    *,
    tool_name: str,
    tool_use_id: str,
    duration_ms: int | None,
    ts: int,
    session_id: str | None,
    user_id: str,
    session: Session,
) -> None:
    """Record a Claude tool event that names its request (``request_id``).

    Linked at once when the request's api_request has been recorded; otherwise
    written unlinked and remembered under the request for the api_request to
    link. prompt.id is never used here: it can change in the middle of a request.
    """
    scoped_tool_id = scoped_id(tool_use_id, user_id)
    usage = _claude_usage_by_request.get(request_key)
    inserted = record_tool_call(
        tool_use_id=scoped_tool_id,
        usage_id=usage[0] if usage else None,
        session_id=(usage[1] if usage else None) or session_id,
        tool_name=tool_name,
        duration_ms=duration_ms,
        user_id=user_id,
        client_source="claude-code",
        ts=ts,
        session=session,
    )
    if usage:
        if not inserted:
            # The row may predate the api_request (decision written unlinked,
            # then its request recorded on a pass that lost its correlation state).
            link_tool_call(
                tool_use_id=scoped_tool_id,
                usage_id=usage[0],
                session_id=usage[1],
                user_id=user_id,
                session=session,
            )
        return
    pending = _claude_request_tools.get(request_key, [])
    if (
        scoped_tool_id not in pending
        and len(pending) < CLAUDE_MAX_REQUEST_TOOLS
        and len(str(tool_use_id)) <= AGY_MAX_ID_LEN
    ):
        _claude_request_tools[request_key] = [*pending, scoped_tool_id]


def _link_claude_request_tools(
    request_key: str,
    usage_id: str,
    session_id: str | None,
    user_id: str,
    session: Session,
) -> bool:
    """Publish a recorded api_request and link the tools that arrived before it.

    Returns False, and does nothing, when the row was already published for
    another request: its tools stay unlinked rather than linked to that row.
    """
    owner = _claude_request_by_usage.get(usage_id)
    if owner is not None and owner != request_key:
        return False
    _claude_request_by_usage[usage_id] = request_key
    _claude_usage_by_request[request_key] = (usage_id, session_id)
    for scoped_tool_id in _claude_request_tools.pop(request_key, []):
        link_tool_call(
            tool_use_id=scoped_tool_id,
            usage_id=usage_id,
            session_id=session_id,
            user_id=user_id,
            session=session,
        )
    return True


def _attr(attributes: list, key: str):
    """Extract a value from OTLP attribute list [{key, value: {stringValue|intValue|...}}]."""
    for a in attributes:
        if a.get("key") == key:
            v = a.get("value", {})
            if "intValue" in v:
                return int(v["intValue"])
            if "doubleValue" in v:
                return v["doubleValue"]
            if "stringValue" in v:
                return v["stringValue"]
            if "boolValue" in v:
                return v["boolValue"]
    return None


def _codex_event_ts_ms(attrs: list) -> int | None:
    """Milliseconds from Codex's `event.timestamp` ISO attribute, or None.

    Codex ships timeUnixNano=0 and only sets observedTimeUnixNano (batch flush
    time), which cannot bound request latency. `event.timestamp` is stamped when
    the event is produced, so differences between events are real durations.
    """
    value = _attr(attrs, "event.timestamp")
    if not isinstance(value, str):
        return None
    try:
        return int(
            datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
        )
    except ValueError:
        return None


def _optional_int(value) -> int | None:
    # Metadata uses this lenient helper; token counts use strict int() at their call sites.
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _optional_int_attr(
    attrs: list, key: str, *, default: int | None = None
) -> int | None:
    try:
        value = _attr(attrs, key)
        return default if value is None else _optional_int(value)
    except (TypeError, ValueError, OverflowError):
        # _attr also converts intValue, which can itself be malformed.
        return None


def _usage_ts_us(record: dict) -> int | None:
    time_ns = record.get("timeUnixNano")
    if time_ns is None or str(time_ns) == "0":
        time_ns = record.get("observedTimeUnixNano")
    return int(time_ns) // 1000 if time_ns is not None and int(time_ns) else None


def _record_ts_ms(record: dict) -> int:
    """Milliseconds from a log record, falling back to observedTimeUnixNano.

    Codex tool events ship timeUnixNano=0 with only the observation time set;
    without the fallback the buffer entry looks stale and gets evicted before
    the matching usage event arrives.
    """
    time_ns = record.get("timeUnixNano")
    if time_ns is None or str(time_ns) == "0":
        time_ns = record.get("observedTimeUnixNano")
    if time_ns is None:
        return 0
    try:
        return int(time_ns) // 1_000_000
    except (TypeError, ValueError):
        return 0


def _buffer_tool_call(
    buffer: MutableMapping[str, list[dict]],
    key: str | None,
    *,
    tool_name: str,
    tool_use_id: str,
    ts: int,
    duration_ms: int | None = None,
    max_entries: int | None = None,
) -> None:
    """Buffer a tool call, merging on tool_use_id so redelivery can't double count."""
    if not key:
        return
    entries = buffer.setdefault(key, [])
    for entry in entries:
        if entry["tool_use_id"] == tool_use_id:
            if tool_name:
                entry["tool_name"] = tool_name
            if duration_ms is not None:
                entry["duration_ms"] = duration_ms
            buffer[key] = entries
            return
    if max_entries is not None and len(entries) >= max_entries:
        return
    entries.append(
        {
            "tool_name": tool_name,
            "tool_use_id": tool_use_id,
            "ts": ts,
            "duration_ms": duration_ms,
        }
    )

    buffer[key] = entries


def _buffer_tool_duration(
    buffer: MutableMapping[str, list[dict]],
    key: str | None,
    tool_use_id: str,
    duration_ms: int | None,
) -> bool:
    """Attach the duration from a trailing tool_result to an already-buffered call.

    Only enriches existing entries; a result without a matching decision/name
    event returns False so it can be matched against an already-persisted row.
    """
    if not key or duration_ms is None:
        return False
    entries = buffer.get(key, [])
    for entry in entries:
        if entry["tool_use_id"] == tool_use_id:
            entry["duration_ms"] = duration_ms
            buffer[key] = entries
            return True
    return False


def _pop_buffered_tool(
    buffer: MutableMapping[str, list[dict]], key: str | None, tool_use_id: str
) -> dict | None:
    """Remove and return a buffered tool call by id, or None when unmatched."""
    if not key or not tool_use_id:
        return None
    entries = buffer.get(key)
    if not entries:
        return None
    for index, entry in enumerate(entries):
        if entry["tool_use_id"] == tool_use_id:
            entries.pop(index)
            if not entries:
                del buffer[key]
            else:
                buffer[key] = entries
            return entry
    return None


def _flush_claude_tools(
    prompt_key: str,
    usage_id: str,
    session_id: str | None,
    user_id: str,
    usage_start_ms: int,
    session: Session,
) -> None:
    """Record buffered Claude tools that will never get a tool_result.

    A new api_request for the same prompt can only start after every tool of the
    previous request has produced its result, so any entry decided before this
    request started is result-less (for example a rejected tool).
    """
    entries = _claude_tool_buffer.get(prompt_key)
    if not entries:
        return
    remaining = []
    for entry in entries:
        if entry["ts"] >= usage_start_ms:
            remaining.append(entry)
            continue
        record_tool_call(
            tool_use_id=scoped_id(entry["tool_use_id"], user_id),
            usage_id=usage_id,
            session_id=session_id,
            tool_name=entry["tool_name"],
            duration_ms=entry.get("duration_ms"),
            user_id=user_id,
            client_source="claude-code",
            ts=entry["ts"],
            session=session,
        )
    if remaining:
        _claude_tool_buffer[prompt_key] = remaining
    else:
        _claude_tool_buffer.pop(prompt_key, None)


def _resource_attr(resource: dict, key: str):
    return _attr(resource.get("attributes", []), key)


_PROVIDER_KEYS = (
    PROVIDER_ATTRIBUTE,
    "provider",
    HOST_ATTRIBUTE,
    CLAUDE_CUSTOM_BASE_URL,
)


def _provider_fields(agent: str, attrs: list, **extra) -> dict:
    """provider/base_url fields from the record's client-reported values."""
    values = {key: _attr(attrs, key) for key in _PROVIDER_KEYS}
    return provider_metadata(agent, {**values, **extra})


def _usage_session_id(
    *,
    service_name: str,
    attrs: list,
    resource_session_id: str,
) -> str | None:
    if service_name in CODEX_SERVICE_NAMES:
        conversation_id = _attr(attrs, "conversation.id")
        return str(conversation_id) if conversation_id else None

    attr_session_id = _attr(attrs, "session.id")
    if attr_session_id:
        return str(attr_session_id)

    if resource_session_id:
        return str(resource_session_id)

    return None


def _state_key(identifier) -> str | None:
    if not identifier:
        return None

    return str(identifier)


class PromptLengthTracker:
    """Tracks prompt-event lengths until the later OTLP usage event is written."""

    def __init__(self, prompt_events: set[str]):
        self._prompt_events = prompt_events
        self._state = SharedMapping("otlp:prompt-length")

    def record_prompt_event(
        self,
        service_name: str,
        attrs: list,
        session_id: str,
        user_id: str,
    ) -> None:
        """Store prompt_length from prompt-only events for later usage rows."""
        prompt_length = _optional_int_attr(attrs, "prompt_length")
        if prompt_length is None:
            return

        event_name = _attr(attrs, "event.name") or ""
        if event_name not in self._prompt_events:
            return

        key = self._key_for(service_name, attrs, session_id, user_id)
        if key is None:
            return

        state = self._state.get(key, {"values": []})
        state["values"].append(prompt_length)
        self._state[key] = state

    def consume_for_usage_event(
        self,
        service_name: str,
        attrs: list,
        session_id: str,
        user_id: str,
    ) -> int:
        """Return the prompt length for a usage row, preferring an inline value when present."""
        prompt_length = _optional_int_attr(attrs, "prompt_length")
        if prompt_length is not None:
            return prompt_length

        key = self._key_for(service_name, attrs, session_id, user_id)
        if key is None:
            return 0

        state = self._state.get(key)
        if not state:
            return 0

        if not state["values"]:
            del self._state[key]
            return 0

        value = state["values"].pop(0)
        if not state["values"]:
            del self._state[key]
        else:
            self._state[key] = state
        return value

    def _key_for(
        self,
        service_name: str,
        attrs: list,
        session_id: str,
        user_id: str,
    ) -> str | None:
        """Build a stable correlation key from the strongest ID the client exposes."""
        prompt_id = _claude_prompt_id(attrs)
        if prompt_id:
            key = f"{service_name}:prompt:{prompt_id}"
            return scoped_id(key, user_id)

        conversation_id = _attr(attrs, "conversation.id")
        if conversation_id:
            key = f"{service_name}:conversation:{conversation_id}"
            return scoped_id(key, user_id)

        attr_session_id = _attr(attrs, "session.id") or session_id
        if attr_session_id:
            key = f"{service_name}:session:{attr_session_id}"
            return scoped_id(key, user_id)

        return None


PROMPT_LENGTH_TRACKER = PromptLengthTracker({"user_prompt", "codex.user_prompt"})


def _extract_claude_fields(
    record: dict,
    attrs: list,
    session_id: str,
    *,
    user_id: str,
) -> dict:
    """Extract normalized usage fields from a Claude OTLP record."""
    ts = _usage_ts_us(record)

    input_tokens = _attr(attrs, "input_tokens")
    output_tokens = _attr(attrs, "output_tokens")
    cache_read = _attr(attrs, "cache_read_tokens")
    cache_create = _attr(attrs, "cache_creation_tokens")
    status = _optional_int_attr(attrs, "status_code")
    ttft_ms = _optional_int_attr(attrs, "ttft_ms")
    if ttft_ms is not None and ttft_ms <= 0:
        ttft_ms = None

    # prompt_tokens = raw input + cache reads (what the model actually processed)
    prompt_tokens = (int(input_tokens or 0)) + (int(cache_read or 0))
    prompt_length = PROMPT_LENGTH_TRACKER.consume_for_usage_event(
        "claude-code", attrs, session_id, user_id=user_id
    )
    completion_tokens = int(output_tokens) if output_tokens is not None else None
    cached_tokens = int(cache_read) if cache_read is not None else None
    usage_session_id = _attr(attrs, "session.id") or session_id or None

    total = prompt_tokens + int(output_tokens or 0) + int(cache_create or 0)

    return {
        "ts": ts,
        **_provider_fields("claude", attrs),
        "model": _attr(attrs, "model") or "claude-unknown",
        "client_source": "claude-code",
        "session_id": usage_session_id,
        "endpoint": "otlp",
        "prompt_tokens": prompt_tokens,
        "prompt_length": prompt_length,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_creation_tokens": int(cache_create)
        if cache_create is not None
        else None,
        "reasoning_tokens": None,
        "tool_tokens": None,
        "total_tokens": total,
        "latency_ms": _optional_int_attr(attrs, "duration_ms"),
        "ttft_ms": ttft_ms,
        "status": status,
        "effort": normalize_effort(_attr(attrs, "effort")),
        "user_id": user_id,
    }


def _extract_opencode_fields(
    record: dict,
    attrs: list,
    session_id: str,
    client_source: str = "opencode",
    *,
    user_id: str,
) -> dict:
    """Extract normalized usage fields from an OpenCode or Kilo OTLP record."""
    ts = _usage_ts_us(record)

    input_tokens = _attr(attrs, "input_token_count")
    output_tokens = _attr(attrs, "output_token_count")
    reasoning = _attr(attrs, "reasoning_token_count")
    cached = _attr(attrs, "cached_token_count")
    cache_create = _attr(attrs, "cache_creation_token_count")
    prompt_length = _optional_int_attr(attrs, "prompt_length", default=0)
    duration_ms = _optional_int_attr(attrs, "duration_ms")
    ttft_ms = _optional_int_attr(attrs, "ttft_ms")
    status = _optional_int_attr(attrs, "http.response.status_code")
    if status is None:
        status = _optional_int_attr(attrs, "status_code")
    if status is None:
        status = _optional_int_attr(attrs, "http.status_code")
    model = _attr(attrs, "model") or f"{client_source}-unknown"
    usage_session_id = _attr(attrs, "session.id") or session_id or None

    prompt_tokens = (int(input_tokens or 0)) + (int(cached or 0))
    cached_tokens = int(cached) if cached is not None else None

    # Include reasoning in completion_tokens so reasoning_tokens is a subset,
    # matching the codex convention (OpenAI-style).
    if output_tokens is not None:
        completion_tokens = int(output_tokens) + int(reasoning or 0)
    else:
        completion_tokens = None

    # Include cache-creation so total matches the proxy's prompt+completion+
    # cache_creation computation (the source's total_token_count includes it).
    normalized_total = (
        prompt_tokens + int(completion_tokens or 0) + int(cache_create or 0)
    )

    # Pop buffered tool calls for this message.id
    message_id = _attr(attrs, "message.id")
    tool_info: list[dict] = []
    message_key = scoped_id(message_id, user_id) if message_id else None
    if message_key and message_key in _opencode_tool_buffer:
        tool_info = _opencode_tool_buffer.pop(message_key)

    return {
        "ts": ts,
        **_provider_fields(client_source, attrs),
        "model": model,
        "client_source": client_source,
        "session_id": usage_session_id,
        "endpoint": "otlp",
        "prompt_tokens": prompt_tokens,
        "prompt_length": prompt_length,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_creation_tokens": int(cache_create)
        if cache_create is not None
        else None,
        "reasoning_tokens": int(reasoning) if reasoning is not None else None,
        "tool_tokens": None,
        "total_tokens": normalized_total,
        "latency_ms": duration_ms,
        "ttft_ms": ttft_ms,
        "status": status,
        # The plugin's variant name; a custom (non-level) name is stored as NULL.
        "effort": normalize_effort(_attr(attrs, "variant")),
        "user_id": user_id,
        "_tool_info": tool_info,
    }


def _parse_opencode_record(
    record: dict,
    attrs: list,
    session_id: str,
    client_source: str = "opencode",
    *,
    user_id: str,
    device_id: str,
    session: Session,
) -> None:
    fields = _extract_opencode_fields(
        record,
        attrs,
        session_id,
        client_source=client_source,
        user_id=user_id,
    )
    tool_calls = fields.pop("_tool_info", [])
    usage = record_usage(**fields, device_id=device_id, session=session)
    if usage:
        for tool_info in tool_calls:
            record_tool_call(
                tool_use_id=scoped_id(tool_info["tool_use_id"], user_id),
                usage_id=usage.id,
                session_id=usage.session_id,
                tool_name=tool_info["tool_name"],
                duration_ms=tool_info.get("duration_ms"),
                user_id=user_id,
                client_source=client_source,
                ts=tool_info["ts"],
                session=session,
            )


def _valid_agy_identifier(value: object) -> bool:
    return isinstance(value, str) and _AGY_IDENTIFIER.fullmatch(value) is not None


def _agy_tool_key(
    identifier: str, user_id: str, device_id: str, session_id: str | None
) -> str:
    return json.dumps([user_id, device_id, session_id, identifier])


def _split_agy_model_effort(raw_model: str) -> tuple[str, str | None]:
    base_model, _, suffix = raw_model.rpartition("-")
    effort = suffix.lower()
    if not base_model or effort not in {"low", "medium", "high", "xhigh", "max"}:
        return raw_model, None
    if effort == "max" and base_model.lower().endswith(("codex", "qwen")):
        return raw_model, None
    return base_model, effort


def _parse_agy_record(
    record: dict,
    attrs: list,
    session_id: str | None,
    *,
    user_id: str,
    device_id: str,
    session: Session,
) -> None:
    def token_count(key: str) -> int | None:
        value = _attr(attrs, key)
        return int(value) if value is not None else None

    raw_input = token_count("input_tokens")
    cached = token_count("cache_read_tokens")
    completion = token_count("output_tokens")
    cache_creation = token_count("cache_creation_tokens")
    message_id = _attr(attrs, "message.id")
    tool_calls: list[dict] = []
    if isinstance(message_id, str) and 0 < len(message_id) <= AGY_MAX_ID_LEN:
        # Clear buffered decisions even for a duplicate or tokenless completion.
        tool_calls = _agy_tool_buffer.pop(
            _agy_tool_key(message_id, user_id, device_id, session_id), []
        )
    if all(count is None for count in (raw_input, cached, completion, cache_creation)):
        return
    raw_model = _attr(attrs, "model")
    model, effort = _split_agy_model_effort(
        raw_model if _valid_agy_identifier(raw_model) else "agy-unknown"
    )
    # Antigravity reports disjoint token counts. Pricing expects prompt tokens
    # to include cache reads so it can subtract them to recover uncached input.
    prompt_tokens = (raw_input or 0) + (cached or 0)
    usage = record_usage(
        ts=_usage_ts_us(record),
        **_provider_fields("agy", attrs),
        model=model,
        user_id=user_id,
        device_id=device_id,
        client_source="agy",
        session_id=session_id,
        endpoint="otlp",
        prompt_tokens=prompt_tokens,
        completion_tokens=completion,
        cached_tokens=cached,
        cache_creation_tokens=cache_creation,
        total_tokens=prompt_tokens + (completion or 0) + (cache_creation or 0),
        latency_ms=_optional_int_attr(attrs, "duration_ms"),
        status=_optional_int_attr(attrs, "http.response.status_code"),
        effort=effort,
        idempotency_key=(
            message_id
            if isinstance(message_id, str) and 0 < len(message_id) <= AGY_MAX_ID_LEN
            else None
        ),
        session=session,
    )
    if usage:
        for tool_info in tool_calls:
            tool_key = _agy_tool_key(
                tool_info["tool_use_id"], user_id, device_id, session_id
            )
            tool_id = hashlib.sha256(tool_key.encode()).hexdigest()
            record_tool_call(
                tool_use_id=f"agy:{tool_id}",
                usage_id=usage.id,
                session_id=usage.session_id,
                tool_name=tool_info["tool_name"],
                duration_ms=tool_info["duration_ms"],
                user_id=user_id,
                client_source="agy",
                ts=tool_info["ts"],
                session=session,
            )


_MCODE_TOKEN_ATTRIBUTES = {
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "reasoning_token_count",
}
_MCODE_CHECKED = {"model", "provider", "tool_name", *_MCODE_TOKEN_ATTRIBUTES}


def _valid_mcode_attribute(key: str, value: object) -> bool:
    if key in _MCODE_TOKEN_ATTRIBUTES:
        return (
            isinstance(value, (int, str))
            and not isinstance(value, bool)
            # Non-negative, within int64, and int() cannot raise.
            and re.fullmatch(r"[0-9]{1,18}", str(value)) is not None
        )
    if key == "model":
        return isinstance(value, str) and _MCODE_MODEL.fullmatch(value) is not None
    if key == "provider":
        return valid_provider(value)
    return _valid_agy_identifier(value)  # tool_name


def _parse_mcode_record(
    record: dict,
    attrs: list,
    session_id: str | None,
    *,
    user_id: str,
    device_id: str,
    session: Session,
) -> None:
    def token_count(key: str) -> int | None:
        value = _attr(attrs, key)
        return int(value) if value is not None else None

    message_id = _attr(attrs, "message.id")
    valid_id = isinstance(message_id, str) and 0 < len(message_id) <= AGY_MAX_ID_LEN
    # Clear buffered decisions even for a duplicate or tokenless completion.
    tool_calls = (
        _mcode_tool_buffer.pop(
            _agy_tool_key(message_id, user_id, device_id, session_id), []
        )
        if valid_id
        else []
    )
    model = _attr(attrs, "model")
    if not valid_id or not _valid_mcode_attribute("model", model):
        return  # The ledger row id is the only dedup key; no model, no price.
    raw_input = token_count("input_tokens")
    cached = token_count("cache_read_tokens")
    completion = token_count("output_tokens")
    cache_creation = token_count("cache_creation_tokens")
    # The ledger's input, cache read and cache write counts are disjoint.
    # Pricing expects prompt tokens to include cache reads.
    prompt_tokens = (raw_input or 0) + (cached or 0)
    usage = record_usage(
        ts=_usage_ts_us(record),
        **_provider_fields("mcode", attrs),
        model=model,
        user_id=user_id,
        device_id=device_id,
        client_source="mcode",
        session_id=session_id,
        endpoint="otlp",
        prompt_tokens=prompt_tokens,
        completion_tokens=completion,
        cached_tokens=cached,
        cache_creation_tokens=cache_creation,
        # ponytail: passed as reported; whether output_tokens includes it is
        # unverified for mcode's OpenAI-style adapters.
        reasoning_tokens=token_count("reasoning_token_count"),
        total_tokens=prompt_tokens + (completion or 0) + (cache_creation or 0),
        status=_optional_int_attr(attrs, "http.response.status_code"),
        idempotency_key=message_id,
        session=session,
    )
    if usage:
        for tool_info in tool_calls:
            tool_key = _agy_tool_key(
                tool_info["tool_use_id"], user_id, device_id, session_id
            )
            record_tool_call(
                tool_use_id=f"mcode:{hashlib.sha256(tool_key.encode()).hexdigest()}",
                usage_id=usage.id,
                session_id=usage.session_id,
                tool_name=tool_info["tool_name"],
                duration_ms=tool_info["duration_ms"],
                user_id=user_id,
                client_source="mcode",
                ts=tool_info["ts"],
                session=session,
            )


def _codex_state_for(attrs: list, user_id: str) -> tuple[str, dict] | None:
    """Return the key and mutable per-conversation Codex state.

    Returns None for events without a conversation id (for example the
    `/models` api_request that Codex emits alongside a websocket session).
    """
    conv_id = _attr(attrs, "conversation.id")
    state_key = _state_key(conv_id)
    if not state_key:
        return None
    state_key = scoped_id(state_key, user_id)
    return state_key, codex_state.get(state_key, {})


def _handle_codex_state_event(attrs: list, user_id: str) -> bool:
    """Handle Codex state-only events.

    Returns True when the event was consumed without producing a usage row.

    Codex reports no total duration on the token-bearing response.completed
    event. It does emit the request send (`codex.websocket_request`) and, in
    HTTP mode, the request end with its own duration (`codex.api_request`).
    Cache whichever arrives so response.completed can derive per-request latency.
    """
    event_kind = _attr(attrs, "event.kind")
    event_name = _attr(attrs, "event.name")

    if event_name == "codex.websocket_request":
        start_ms = _codex_event_ts_ms(attrs)
        entry = _codex_state_for(attrs, user_id)
        if entry is not None and start_ms is not None:
            key, state = entry
            state["start_ms"] = start_ms
            codex_state[key] = state
        return True

    if event_kind == CODEX_API_REQUEST_EVENT or event_name == CODEX_API_REQUEST_EVENT:
        duration = _optional_int_attr(attrs, "duration_ms")
        entry = _codex_state_for(attrs, user_id)
        if entry is not None and duration is not None:
            key, state = entry
            state["duration_ms"] = duration
            codex_state[key] = state
        return True

    if event_kind == "response.created":
        duration = _optional_int_attr(attrs, "duration_ms")
        entry = _codex_state_for(attrs, user_id)
        if entry is not None and duration is not None:
            key, state = entry
            state["ttft_ms"] = duration
            codex_state[key] = state
        return True

    return False


def _extract_codex_fields(
    record: dict,
    attrs: list,
    service_name: str,
    *,
    user_id: str,
) -> dict | None:
    """Extract normalized usage fields from a Codex OTLP response.completed record."""
    event_kind = _attr(attrs, "event.kind")

    if event_kind != "response.completed":
        return None

    # Only parse if we have token counts (to avoid the other response.completed event)
    input_tokens = _attr(attrs, "input_token_count")
    if input_tokens is None:
        return None

    # Codex ships timeUnixNano=0 and only sets observedTimeUnixNano (batch flush
    # time), which can land well after the real completion. Prefer the event's
    # own timestamp so ts agrees with the latency derived below.
    completed_ms = _codex_event_ts_ms(attrs)
    ts: int | None
    if completed_ms is not None:
        ts = completed_ms * 1000  # ms -> us
    else:
        ts = _usage_ts_us(record)

    conv_id = _attr(attrs, "conversation.id")
    usage_session_id = str(conv_id) if conv_id is not None else None
    output_tokens = _attr(attrs, "output_token_count")
    cached_tokens = _attr(attrs, "cached_token_count")
    reasoning_tokens = _attr(attrs, "reasoning_token_count")
    latency_ms = _optional_int_attr(attrs, "duration_ms")
    status = _optional_int_attr(attrs, "http.response.status_code")
    # Codex >=0.157 reports time-to-first-token directly on response.completed.
    ttft_ms = _optional_int_attr(attrs, "ttft_ms")

    # Turn the cached request start/duration into a per-request latency. Codex
    # never reports total duration on response.completed itself.
    state_key = _state_key(conv_id)
    state_key = scoped_id(state_key, user_id) if state_key else None
    state = codex_state.pop(state_key, None) if state_key else None
    if state is not None:
        if "duration_ms" in state:
            latency_ms = state["duration_ms"]
        elif "start_ms" in state:
            if completed_ms is not None and completed_ms >= state["start_ms"]:
                latency_ms = completed_ms - state["start_ms"]
        if ttft_ms is None and "ttft_ms" in state:
            ttft_ms = state["ttft_ms"]

    prompt_tokens = int(input_tokens or 0)
    completion_tokens = int(output_tokens or 0)
    total_tokens = prompt_tokens + completion_tokens
    prompt_length = PROMPT_LENGTH_TRACKER.consume_for_usage_event(
        service_name, attrs, "", user_id=user_id
    )
    model = _attr(attrs, "model") or "codex-unknown"

    # Pop buffered tool calls for this conversation.id
    conv_id = _attr(attrs, "conversation.id")
    tool_info: list[dict] = []
    conversation_key = scoped_id(conv_id, user_id) if conv_id else None
    if conversation_key and conversation_key in _codex_tool_buffer:
        tool_info = _codex_tool_buffer.pop(conversation_key)

    return {
        "ts": ts,
        **_provider_fields(
            "codex",
            attrs,
            provider_name=_codex_provider_names.get(state_key) if state_key else None,
        ),
        "model": model,
        "client_source": "codex",
        "session_id": usage_session_id,
        "endpoint": "otlp",
        "prompt_tokens": prompt_tokens,
        "prompt_length": prompt_length,
        "completion_tokens": completion_tokens,
        "cached_tokens": int(cached_tokens) if cached_tokens is not None else None,
        "reasoning_tokens": int(reasoning_tokens)
        if reasoning_tokens is not None
        else None,
        # Codex tool_token_count is total usage, not a separate tool count.
        "tool_tokens": None,
        "total_tokens": total_tokens,
        "latency_ms": latency_ms,
        "ttft_ms": ttft_ms,
        "cache_creation_tokens": None,
        "status": status,
        # Absent on the startup prewarm response: NULL, not "default".
        "effort": normalize_effort(_attr(attrs, "model_reasoning_effort")),
        "user_id": user_id,
        "_tool_info": tool_info,
    }


def _parse_log_record(
    record: dict,
    service_name: str,
    resource_session_id: str,
    *,
    user_id: str,
    device_id: str,
    session: Session,
) -> None:
    if service_name in RETIRED_SERVICE_NAMES:
        return

    attrs = record.get("attributes", [])
    usage_session_id = _usage_session_id(
        service_name=service_name,
        attrs=attrs,
        resource_session_id=resource_session_id,
    )
    PROMPT_LENGTH_TRACKER.record_prompt_event(
        service_name,
        attrs,
        usage_session_id or "",
        user_id=user_id,
    )
    event_name = _attr(attrs, "event.name") or ""

    # Associate tool events with usage rows. The decision event carries the
    # tool name, the trailing result event the duration. Claude events with a
    # request_id are recorded at once, linked by it; the rest are buffered.
    ts_attr = _record_ts_ms(record)
    claude_request_key = (
        _claude_request_key(attrs, user_id) if service_name == "claude-code" else None
    )
    if (
        event_name in ("tool_decision", "tool_result")
        and claude_request_key
        and (tool_use_id := _attr(attrs, "tool_use_id"))
    ):
        duration_ms = (
            _optional_int_attr(attrs, "duration_ms")
            if event_name == "tool_result"
            else None
        )
        _record_claude_tool_by_request(
            claude_request_key,
            tool_name=_attr(attrs, "tool_name") or "",
            tool_use_id=tool_use_id,
            duration_ms=duration_ms,
            # A result that arrives before its decision dates the call to the
            # decision: its own time minus the tool's duration.
            ts=ts_attr - duration_ms
            if duration_ms is not None and ts_attr > 0
            else ts_attr,
            session_id=usage_session_id,
            user_id=user_id,
            session=session,
        )
    elif event_name == "tool_decision" and service_name == "claude-code":
        _buffer_tool_call(
            _claude_tool_buffer,
            _claude_prompt_key(attrs, user_id),
            tool_name=_attr(attrs, "tool_name") or "",
            tool_use_id=_attr(attrs, "tool_use_id") or _fallback_tool_use_id(),
            ts=ts_attr,
        )
    elif event_name == "tool_result" and service_name == "claude-code":
        # Record the tool as soon as its duration is known, attached to the
        # request that produced it (the last usage row for this prompt). A
        # following request cannot complete before this result exists.
        prompt_key = _claude_prompt_key(attrs, user_id)
        tool_use_id = _attr(attrs, "tool_use_id") or ""
        duration_ms = _optional_int_attr(attrs, "duration_ms")
        last = _claude_last_usage.get(prompt_key) if prompt_key else None
        entry = _pop_buffered_tool(_claude_tool_buffer, prompt_key, tool_use_id)
        synthesized = False
        if entry is None and tool_use_id:
            # The decision expired while the tool waited, or never arrived: the
            # result event alone carries everything the row needs. Its decision
            # time is the result time minus the tool's own duration, when the
            # event carries a time at all.
            synthesized = True
            entry = {
                "tool_name": _attr(attrs, "tool_name") or "",
                "tool_use_id": tool_use_id,
                "ts": ts_attr - duration_ms
                if duration_ms is not None and ts_attr > 0
                else ts_attr,
            }
        if entry is not None:
            linked = (
                last
                if last is not None
                and (
                    not synthesized
                    or last[2] <= (entry["ts"] + CLAUDE_TOOL_FLUSH_GRACE_MS) * 1000
                )
                else None
            )
            record_tool_call(
                tool_use_id=scoped_id(entry["tool_use_id"], user_id),
                usage_id=linked[0] if linked is not None else None,
                session_id=(linked[1] if linked is not None else None)
                or usage_session_id,
                tool_name=entry["tool_name"],
                duration_ms=duration_ms,
                user_id=user_id,
                client_source="claude-code",
                ts=entry["ts"],
                session=session,
            )
    elif event_name == "codex.tool_decision" and service_name in CODEX_SERVICE_NAMES:
        conv_id = _attr(attrs, "conversation.id")
        tool_name = _attr(attrs, "tool_name") or ""
        # Skip the exec wrapper — only keep native tool names
        if tool_name != "exec":
            _buffer_tool_call(
                _codex_tool_buffer,
                scoped_id(conv_id, user_id) if conv_id else None,
                tool_name=tool_name,
                tool_use_id=_attr(attrs, "call_id") or _fallback_tool_use_id(),
                ts=ts_attr,
            )
    elif event_name == "codex.tool_result" and service_name in CODEX_SERVICE_NAMES:
        conv_id = _attr(attrs, "conversation.id")
        call_id = _attr(attrs, "call_id") or ""
        duration_ms = _optional_int_attr(attrs, "duration_ms")
        matched_buffer = _buffer_tool_duration(
            _codex_tool_buffer,
            scoped_id(conv_id, user_id) if conv_id else None,
            call_id,
            duration_ms,
        )
        if not matched_buffer and call_id and duration_ms is not None:
            # The following response.completed can flush and persist a tool
            # before Codex's separate tool_result event reaches the collector.
            # In that case, enrich the existing row instead of dropping timing.
            update_tool_call_duration(
                tool_use_id=scoped_id(call_id, user_id),
                user_id=user_id,
                client_source="codex",
                duration_ms=duration_ms,
                session=session,
            )
    elif (
        service_name in ({"opencode"} | KILO_SERVICE_NAMES)
        and event_name == f"{service_name}.tool_decision"
    ):
        message_id = _attr(attrs, "message.id")
        tool_name = _attr(attrs, "tool_name") or ""
        if message_id and tool_name:
            _buffer_tool_call(
                _opencode_tool_buffer,
                scoped_id(message_id, user_id),
                tool_name=tool_name,
                tool_use_id=_attr(attrs, "call_id") or _fallback_tool_use_id(),
                ts=ts_attr,
                duration_ms=_optional_int_attr(attrs, "duration_ms"),
            )
    elif event_name == AGY_TOOL_DECISION_EVENT and service_name in AGY_SERVICE_NAMES:
        message_id = _attr(attrs, "message.id")
        tool_name = _attr(attrs, "tool_name")
        call_id = _attr(attrs, "call_id")
        if (
            isinstance(message_id, str)
            and 0 < len(message_id) <= AGY_MAX_ID_LEN
            and _valid_agy_identifier(tool_name)
            and (
                call_id is None
                or isinstance(call_id, str)
                and len(call_id) <= AGY_MAX_ID_LEN
            )
        ):
            _buffer_tool_call(
                _agy_tool_buffer,
                _agy_tool_key(message_id, user_id, device_id, usage_session_id),
                tool_name=tool_name,
                tool_use_id=call_id or _fallback_tool_use_id(),
                ts=ts_attr,
                duration_ms=_optional_int_attr(attrs, "duration_ms"),
                max_entries=AGY_MAX_BUFFERED_TOOLS,
            )
    elif (
        event_name == MCODE_TOOL_DECISION_EVENT and service_name in MCODE_SERVICE_NAMES
    ):
        message_id = _attr(attrs, "message.id")
        tool_name = _attr(attrs, "tool_name")
        call_id = _attr(attrs, "call_id")
        if (
            isinstance(message_id, str)
            and 0 < len(message_id) <= AGY_MAX_ID_LEN
            and _valid_agy_identifier(tool_name)
            and isinstance(call_id, str)
            and 0 < len(call_id) <= AGY_MAX_ID_LEN
        ):
            _buffer_tool_call(
                _mcode_tool_buffer,
                _agy_tool_key(message_id, user_id, device_id, usage_session_id),
                tool_name=tool_name,
                tool_use_id=call_id,
                ts=ts_attr,
                duration_ms=_optional_int_attr(attrs, "duration_ms"),
                max_entries=AGY_MAX_BUFFERED_TOOLS,
            )

    if (
        event_name == CLAUDE_EVENT or event_name == "api_request"
    ) and service_name == "claude-code":
        fields: dict | None = _extract_claude_fields(
            record, attrs, usage_session_id or "", user_id=user_id
        )
        if fields is not None:
            usage = record_usage(
                **fields,
                device_id=device_id,
                return_on_repeat=True,
                session=session,
            )
            if (
                usage
                and claude_request_key
                and not _link_claude_request_tools(
                    claude_request_key, usage.id, usage.session_id, user_id, session
                )
            ):
                usage = None  # another request's row: no follow-up work
            if usage:
                # Older clients send no request_id on tool events: correlate
                # those by prompt.id and timing.
                prompt_key = _claude_prompt_key(attrs, user_id)
                has_event_time = fields["ts"] is not None
                usage_ts_us = fields["ts"] if has_event_time else usage.ts
                usage_ts_ms = usage_ts_us // 1000
                latency_ms = int(fields.get("latency_ms") or 0)
                # Treat an unknown latency as the grace window so a tool whose
                # decision lands just before the request completes is not
                # mistaken for a result-less one.
                window_ms = latency_ms if latency_ms > 0 else CLAUDE_TOOL_FLUSH_GRACE_MS
                if prompt_key:
                    # A late redelivery of an older request must not move the
                    # prompt's latest-request pointer back, nor claim its tools.
                    previous = _claude_last_usage.get(prompt_key)
                    if previous is None or previous[2] <= usage_ts_us:
                        _flush_claude_tools(
                            prompt_key,
                            usage.id,
                            usage.session_id,
                            user_id,
                            (usage_ts_ms if has_event_time else 0) - window_ms,
                            session=session,
                        )
                        _claude_last_usage[prompt_key] = (
                            usage.id,
                            usage.session_id,
                            usage_ts_us,
                        )
    elif event_name == CODEX_EVENT and service_name in CODEX_SERVICE_NAMES:
        if _handle_codex_state_event(attrs, user_id=user_id):
            return
        fields = _extract_codex_fields(record, attrs, service_name, user_id=user_id)
        if fields is not None:
            tool_calls = fields.pop("_tool_info", [])
            usage = record_usage(**fields, device_id=device_id, session=session)
            if usage:
                for tool_info in tool_calls:
                    record_tool_call(
                        tool_use_id=scoped_id(tool_info["tool_use_id"], user_id),
                        usage_id=usage.id,
                        session_id=usage.session_id,
                        tool_name=tool_info["tool_name"],
                        duration_ms=tool_info.get("duration_ms"),
                        user_id=user_id,
                        client_source="codex",
                        ts=tool_info["ts"],
                        session=session,
                    )
    elif event_name == CODEX_API_REQUEST_EVENT and service_name in CODEX_SERVICE_NAMES:
        _handle_codex_state_event(attrs, user_id=user_id)
    elif (
        event_name == "codex.conversation_starts"
        and service_name in CODEX_SERVICE_NAMES
    ):
        conv_id = _attr(attrs, "conversation.id")
        provider_name = _attr(attrs, CODEX_PROVIDER_NAME)
        if conv_id and isinstance(provider_name, str):
            _codex_provider_names[scoped_id(conv_id, user_id)] = provider_name
    elif (
        event_name == "codex.websocket_request" and service_name in CODEX_SERVICE_NAMES
    ):
        _handle_codex_state_event(attrs, user_id=user_id)
    elif event_name == OPENCODE_EVENT and service_name == "opencode":
        _parse_opencode_record(
            record,
            attrs,
            usage_session_id or "",
            user_id=user_id,
            device_id=device_id,
            session=session,
        )
    elif event_name == KILO_EVENT and service_name in KILO_SERVICE_NAMES:
        _parse_opencode_record(
            record,
            attrs,
            usage_session_id or "",
            client_source="kilo",
            user_id=user_id,
            device_id=device_id,
            session=session,
        )
    elif event_name == AGY_EVENT and service_name in AGY_SERVICE_NAMES:
        _parse_agy_record(
            record,
            attrs,
            usage_session_id,
            user_id=user_id,
            device_id=device_id,
            session=session,
        )
    elif event_name == MCODE_EVENT and service_name in MCODE_SERVICE_NAMES:
        _parse_mcode_record(
            record,
            attrs,
            usage_session_id,
            user_id=user_id,
            device_id=device_id,
            session=session,
        )


# Runs only standalone (`uvicorn src.otlp:app`). src/api.py mounts this app
# at /otlp, where Starlette skips it: the API's own lifespan runs init_db().
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    async with consumer_lifespan():
        yield


app = FastAPI(title="tokenage-otlp", lifespan=lifespan)
app.exception_handler(IngestQueueFull)(queue_full_response)
for error in TRANSIENT_DB_ERRORS:
    app.exception_handler(error)(store_unavailable_response)


@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "service": app.title}


async def _read_capped_json(request: Request) -> dict:
    """Read the request body enforcing otlp.max_body_bytes then parse as JSON."""
    max_body = CONFIG.get("otlp", {}).get("max_body_bytes", 2_000_000)
    content_length = request.headers.get("content-length")
    try:
        declared_length = int(content_length) if content_length else None
    except ValueError:
        declared_length = None
    if declared_length is not None and declared_length > max_body:
        raise HTTPException(status_code=413, detail="request body too large")

    body_bytes = bytearray()
    async for chunk in request.stream():
        if len(body_bytes) + len(chunk) > max_body:
            raise HTTPException(status_code=413, detail="request body too large")
        body_bytes.extend(chunk)
    return json.loads(body_bytes)


# Only metadata used by the parser crosses the durable queue boundary. OTLP
# may also carry prompt/response text, tool arguments or a log body.
_QUEUE_ATTRIBUTES = frozenset(
    [
        "cache_creation_token_count",
        "cache_creation_tokens",
        "cache_read_tokens",
        "cached_token_count",
        "call_id",
        "conversation.id",
        "duration_ms",
        "effort",
        "event.kind",
        "event.name",
        "event.timestamp",
        "http.response.status_code",
        "http.status_code",
        "input_token_count",
        "input_tokens",
        "message.id",
        "model",
        "model_reasoning_effort",
        "output_token_count",
        "output_tokens",
        "prompt.id",
        "prompt_id",
        "prompt_length",
        "provider",
        CODEX_PROVIDER_NAME,
        "reasoning_token_count",
        "request_id",
        "session.id",
        "status_code",
        "tool_name",
        "tool_use_id",
        "ttft_ms",
        "variant",
        PROVIDER_ATTRIBUTE,
        HOST_ATTRIBUTE,
        CLAUDE_CUSTOM_BASE_URL,
    ]
)


# Client-sent provider fields: one value of an allowed kind, of that kind's
# type, that passes the check; else dropped here, so a private host never
# reaches the queue and a check never sees an unexpected type. With a private
# host dropped, a `custom` provider is stored as `local`, as new clients send.
_KIND_TYPES = {"stringValue": str, "boolValue": bool}
_PROVIDER_FIELDS: dict[str, tuple[tuple[str, ...], Callable[[Any], bool]]] = {
    PROVIDER_ATTRIBUTE: (("stringValue",), valid_provider),
    HOST_ATTRIBUTE: (
        ("stringValue",),
        lambda v: valid_host(v) and not is_private_host(v),
    ),
    "provider_name": (("stringValue",), lambda v: len(v) <= 128),
    "anthropic.custom_base_url": (
        ("boolValue", "stringValue"),
        lambda v: isinstance(v, bool) or v.lower() in ("true", "false"),
    ),
}


def _queue_record(record: dict, service_name: str = "") -> dict | None:
    """The record's known attributes, or None for an mcode record with a
    malformed token count: dropped whole, never stored as a zero."""
    attributes = []
    private_host = False
    for attr in record.get("attributes", []):
        if attr.get("key") not in _QUEUE_ATTRIBUTES:
            continue
        raw_value = attr.get("value", {})
        value = {
            kind: raw_value[kind]
            for kind in ("stringValue", "intValue", "doubleValue", "boolValue")
            if kind in raw_value
            and isinstance(raw_value[kind], (str, int, float, bool))
        }
        if attr["key"] in _PROVIDER_FIELDS:
            kinds, check = _PROVIDER_FIELDS[attr["key"]]
            [(kind, field)] = value.items() if len(value) == 1 else [("", None)]
            if attr["key"] == HOST_ATTRIBUTE and reported_private_host(field):
                private_host = True
            if (
                kind not in kinds
                or not isinstance(field, _KIND_TYPES[kind])
                or not check(field)
            ):
                continue
        if (
            service_name in AGY_SERVICE_NAMES
            and attr["key"] in {"model", "tool_name"}
            and not _valid_agy_identifier(value.get("stringValue"))
        ):
            continue
        if service_name in MCODE_SERVICE_NAMES and attr["key"] in _MCODE_CHECKED:
            kind = (
                "intValue" if attr["key"] in _MCODE_TOKEN_ATTRIBUTES else "stringValue"
            )
            # One kind only: _attr reads intValue before stringValue.
            if list(value) != [kind] or not _valid_mcode_attribute(
                attr["key"], value[kind]
            ):
                if kind == "intValue":
                    # Reported, not hidden, like the records dropped past
                    # otlp.max_records_per_request: the attribute key only,
                    # never its value, tokens or any other content.
                    log.warning(
                        "Dropped an mcode record with a malformed token count for %s",
                        attr["key"],
                    )
                    return None  # Its buffered tools expire unattached.
                continue
        attributes.append({"key": attr["key"], "value": value})
    if private_host:
        for attr in attributes:
            if attr["key"] in (PROVIDER_ATTRIBUTE, "provider") and attr["value"] == {
                "stringValue": CUSTOM
            }:
                attr["value"] = {"stringValue": LOCAL}
    return {
        "timeUnixNano": record.get("timeUnixNano", "0"),
        "observedTimeUnixNano": record.get("observedTimeUnixNano", "0"),
        "attributes": attributes,
    }


# Provider values that may arrive on the resource (Claude's
# OTEL_RESOURCE_ATTRIBUTES) instead of on each record.
_RESOURCE_PROVIDER_KEYS = (PROVIDER_ATTRIBUTE, HOST_ATTRIBUTE, CLAUDE_CUSTOM_BASE_URL)


def _with_missing_attributes(record: dict, extra: list) -> dict:
    """The record with each of *extra*'s attributes it does not carry itself."""
    attributes = record.get("attributes", [])
    present = {attr.get("key") for attr in attributes}
    missing = [attr for attr in extra if attr["key"] not in present]
    return {**record, "attributes": [*attributes, *missing]} if missing else record


def _codex_header_attributes(request: Request) -> list:
    """Codex's provider headers as attributes; untrusted, so invalid ones drop.
    An IP-literal host passes so ``_queue_record`` stores ``custom`` as ``local``."""
    attributes = []
    for header, key, valid in (
        (PROVIDER_HEADER, PROVIDER_ATTRIBUTE, valid_provider),
        (HOST_HEADER, HOST_ATTRIBUTE, lambda v: valid_host(v) or ip_literal(v)),
    ):
        value = request.headers.get(header)
        if valid(value):
            attributes.append({"key": key, "value": {"stringValue": value}})
    return attributes


def _iter_log_records(body: dict) -> Iterator[tuple[dict, str, str]]:
    """Yield (record, service_name, session_id) for each ingestable record."""
    for resource_log in body.get("resourceLogs", []):
        resource = resource_log.get("resource", {})
        service_name = _resource_attr(resource, "service.name") or ""
        if service_name in RETIRED_SERVICE_NAMES:
            continue
        session_id = _resource_attr(resource, "session.id") or ""
        # At most one attribute per provider key (the first, as _attr reads):
        # duplicates would otherwise be copied into every record below.
        resource_extra = []
        seen_extra: set = set()
        for attr in resource.get("attributes", []):
            key = attr.get("key")
            if key in _RESOURCE_PROVIDER_KEYS and key not in seen_extra:
                seen_extra.add(key)
                resource_extra.append(attr)
        for scope_log in resource_log.get("scopeLogs", []):
            for record in scope_log.get("logRecords", []):
                yield (
                    _with_missing_attributes(record, resource_extra),
                    service_name,
                    session_id,
                )


@app.post("/v1/logs")
async def receive_logs(request: Request):
    # Auth + rate limit + body cap — all before any record is parsed.
    user_id, device_id = await resolve_ingest_request_async(request)

    try:
        body = await _read_capped_json(request)
    except (ValueError, RecursionError):
        # JSON and UTF-8 errors are ValueErrors; deep nesting recurses.
        raise HTTPException(status_code=400, detail="invalid JSON") from None

    max_records = CONFIG.get("otlp", {}).get("max_records_per_request", 1_000)
    records = list(_iter_log_records(body))
    rejected = 0
    if len(records) > max_records:
        rejected = len(records) - max_records
        log.warning(
            "Rejected %d OTLP records past otlp.max_records_per_request=%d",
            rejected,
            max_records,
        )
        records = records[:max_records]

    codex_extra = _codex_header_attributes(request)
    queued = [
        {"kind": "otlp", "device_id": device_id, "record": (q, service, session)}
        for record, service, session in records
        if (
            q := _queue_record(
                _with_missing_attributes(record, codex_extra)
                if service in CODEX_SERVICE_NAMES
                else record,
                service,
            )
        )
        is not None
    ]
    if queued:
        await asyncio.to_thread(publish, user_id, queued)
    if rejected:
        # OTLP partial success: still 200 so the exporter does not retry the same
        # oversized batch forever, but the dropped count is reported, not hidden.
        return {
            "partialSuccess": {
                "rejectedLogRecords": rejected,
                "errorMessage": "record count exceeds otlp.max_records_per_request",
            }
        }
    return {}


@app.post("/v1/metrics")
async def receive_metrics(request: Request):
    return {}


@app.post("/v1/traces")
async def receive_traces(request: Request):
    # Codex latency comes from the log stream; traces are not ingested.
    return {}
