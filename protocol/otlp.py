"""OTLP metadata allowed across both the local spool and server queue boundaries."""

from collections.abc import Callable, Iterator, Mapping
from typing import Any

from protocol.provider import (
    CODEX_SOURCES,
    CUSTOM,
    HOST_ATTRIBUTE,
    HOST_HEADER,
    LOCAL,
    PROVIDER_ATTRIBUTE,
    PROVIDER_HEADER,
    SOURCE_ATTRIBUTE,
    SOURCE_HEADER,
    ip_literal,
    is_private_host,
    reported_private_host,
    valid_host,
    valid_provider,
)

DEFAULT_MAX_RECORDS_PER_REQUEST = 1_000
RETIRED_SERVICE_NAMES = {"gemini-cli"}
CLAUDE_CUSTOM_BASE_URL = "anthropic.custom_base_url"
CODEX_PROVIDER_NAME = "provider_name"
CODEX_SERVICE_NAMES = {"codex_cli_rs", "codex_exec", "codex-app-server"}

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
        "reasoning_effort",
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
        SOURCE_ATTRIBUTE,
        CLAUDE_CUSTOM_BASE_URL,
    ]
)


def valid_codex_source(value: object) -> bool:
    return isinstance(value, str) and value in CODEX_SOURCES


# Client-sent provider fields: one value of an allowed kind, of that kind's
# type, that passes the check; else dropped here, so a private host never
# reaches the queue and a check never sees an unexpected type. With a private
# host dropped, a `custom` provider is stored as `local`, as new clients send.
_KIND_TYPES = {"stringValue": str, "boolValue": bool}
_PROVIDER_FIELDS: dict[str, tuple[tuple[str, ...], Callable[[Any], bool]]] = {
    SOURCE_ATTRIBUTE: (("stringValue",), valid_codex_source),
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


def sanitize_record(record: dict) -> dict:
    """Keep only scalar usage metadata and validated provider fields."""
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
RESOURCE_PROVIDER_KEYS = (
    PROVIDER_ATTRIBUTE,
    HOST_ATTRIBUTE,
    SOURCE_ATTRIBUTE,
    CLAUDE_CUSTOM_BASE_URL,
)


def resource_providers(attributes: list) -> list:
    """Take the first value per key, matching the server's attribute lookup."""
    providers: dict[str, dict] = {}
    for attr in attributes:
        key = attr.get("key")
        if key in RESOURCE_PROVIDER_KEYS:
            providers.setdefault(key, attr)
    return list(providers.values())


def with_missing_attributes(record: dict, extra: list) -> dict:
    """The record with each of *extra*'s attributes it does not carry itself."""
    attributes = record.get("attributes", [])
    present = {attr.get("key") for attr in attributes}
    missing = [attr for attr in extra if attr["key"] not in present]
    return {**record, "attributes": [*attributes, *missing]} if missing else record


def codex_header_attributes(headers: Mapping[str, str]) -> list:
    """Codex's provider and source headers as attributes; untrusted, so invalid ones drop.
    An IP-literal host passes so ``sanitize_record`` stores ``custom`` as ``local``."""
    attributes = []
    for header, key, valid in (
        (SOURCE_HEADER, SOURCE_ATTRIBUTE, valid_codex_source),
        (PROVIDER_HEADER, PROVIDER_ATTRIBUTE, valid_provider),
        (HOST_HEADER, HOST_ATTRIBUTE, lambda v: valid_host(v) or ip_literal(v)),
    ):
        value = headers.get(header)
        if valid(value):
            attributes.append({"key": key, "value": {"stringValue": value}})
    return attributes


def attribute(attributes: list, key: str):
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


def prepare_group(group: dict, codex_extra: list) -> tuple[str, str, Iterator[dict]]:
    """Resolve identity and merge providers before validation, record first,
    then resource, then Codex headers. Only records carry merged providers."""
    attrs = group.get("resource", {}).get("attributes", [])
    service = attribute(attrs, "service.name") or ""
    session = attribute(attrs, "session.id") or ""
    extra = resource_providers(attrs)

    def records() -> Iterator[dict]:
        for scope in group.get("scopeLogs", []):
            for record in scope.get("logRecords", []):
                record = with_missing_attributes(record, extra)
                if service in CODEX_SERVICE_NAMES and codex_extra:
                    record = with_missing_attributes(record, codex_extra)
                yield record

    return service, session, records()
