"""Provider and base URL come from what the client sends, per agent."""

from collections import Counter

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import drain
from tests.test_otlp import _attrs, _authed_client

TS = "1800000000000000000"


def claude_record(**attributes):
    bools = attributes.pop("_bools", {})
    return {
        "timeUnixNano": TS,
        "attributes": _attrs(
            {
                "event.name": "api_request",
                "model": "claude-sonnet-4-5",
                "input_tokens": 10,
                "output_tokens": 5,
                **attributes,
            }
        )
        + [{"key": key, "value": {"boolValue": value}} for key, value in bools.items()],
    }


def codex_record(conversation="conv-1", **attributes):
    return {
        "timeUnixNano": TS,
        "attributes": _attrs(
            {
                "event.name": "codex.sse_event",
                "event.kind": "response.completed",
                "conversation.id": conversation,
                "model": "gpt-5",
                "input_token_count": 10,
                "output_token_count": 5,
                **attributes,
            }
        ),
    }


def codex_start(provider_name=None, conversation="conv-1", **attributes):
    if provider_name is not None:
        attributes["provider_name"] = provider_name
    return {
        "timeUnixNano": TS,
        "attributes": _attrs(
            {
                "event.name": "codex.conversation_starts",
                "conversation.id": conversation,
                **attributes,
            }
        ),
    }


def opencode_record(**attributes):
    return {
        "timeUnixNano": TS,
        "attributes": _attrs(
            {
                "event.name": "opencode.message_completed",
                "model": "some-model",
                "input_token_count": 10,
                "output_token_count": 5,
                **attributes,
            }
        ),
    }


def agy_record(**attributes):
    return {
        "timeUnixNano": TS,
        "attributes": _attrs(
            {
                "event.name": "agy.invocation_completed",
                "model": "gemini-2.5-pro",
                "input_tokens": 10,
                "output_tokens": 5,
                **attributes,
            }
        ),
    }


def mcode_record(**attributes):
    return {
        "timeUnixNano": TS,
        "attributes": _attrs(
            {
                "event.name": "mcode.message_completed",
                "message.id": "store:1",
                "model": "MiniMax-M3",
                "input_tokens": 10,
                "output_tokens": 5,
                **attributes,
            }
        ),
    }


def post(client, service, *records, resource=None, headers=None):
    response = client.post(
        "/v1/logs",
        headers=headers or {},
        json={
            "resourceLogs": [
                {
                    "resource": {
                        "attributes": _attrs({"service.name": service})
                        + (resource or [])
                    },
                    "scopeLogs": [{"logRecords": list(records)}],
                }
            ]
        },
    )
    assert response.status_code == 200
    drain()


def stored(fresh_db):
    """(provider, base_url, base_url provider, base_url source) per row."""
    from src.database.models import Usage

    with Session(fresh_db.database_module.get_engine()) as db:
        return [
            (
                row.provider,
                row.base_url and row.base_url.base_url,
                row.base_url and row.base_url.provider_name,
                row.base_url and row.base_url.source,
            )
            for row in db.scalars(select(Usage)).all()
        ]


GATEWAY = ("openrouter", "https://openrouter.ai", "openrouter", "client")
CLIENT_HOST = {"tokenage.provider": "custom", "tokenage.base_url_host": "openrouter.ai"}


@pytest.mark.parametrize(
    ("service", "record", "default"),
    [
        ("claude-code", claude_record, "anthropic"),
        ("codex_cli_rs", codex_record, "openai"),
        ("opencode", opencode_record, "unknown"),
        ("agy", agy_record, "google"),
        ("mcode", mcode_record, "minimax"),
    ],
)
def test_provider_per_agent(otlp_module, fresh_db, service, record, default):
    client = _authed_client(otlp_module, fresh_db)

    post(client, service, record(**CLIENT_HOST))
    assert stored(fresh_db) == [GATEWAY]

    cases = [
        # Nothing sent: the agent default, no base URL.
        ({}, (default, None, None, None)),
        # Switch off: provider only.
        ({"tokenage.provider": "custom"}, ("custom", None, None, None)),
        # A private host is dropped before the queue and never stored; its
        # `custom` provider is `local`, as new clients send.
        (
            {"tokenage.provider": "custom", "tokenage.base_url_host": "10.0.0.5"},
            ("local", None, None, None),
        ),
        # So is any IP, public ones included, and any name that embeds one.
        (
            {"tokenage.provider": "custom", "tokenage.base_url_host": "8.8.8.8"},
            ("local", None, None, None),
        ),
        (
            {"tokenage.provider": "custom", "tokenage.base_url_host": "10.0.0.0x5"},
            ("local", None, None, None),
        ),
        (
            {"provider": "custom", "tokenage.base_url_host": "10.0.0.5.nip.io"},
            ("local", None, None, None),
        ),
        (
            {"tokenage.provider": "custom", "tokenage.base_url_host": "::1"},
            ("local", None, None, None),
        ),
        # A named provider keeps its name.
        (
            {"tokenage.provider": "openai", "tokenage.base_url_host": "10.0.0.5"},
            ("openai", None, None, None),
        ),
        # Invalid values are ignored.
        (
            {"tokenage.provider": "Bad Name", "tokenage.base_url_host": "a b"},
            (default, None, None, None),
        ),
        # An empty or malformed host is dropped; `custom` stays `custom`.
        (
            {"tokenage.provider": "custom", "tokenage.base_url_host": ""},
            ("custom", None, None, None),
        ),
        (
            {"tokenage.provider": "custom", "tokenage.base_url_host": "{env:VAR}"},
            ("custom", None, None, None),
        ),
    ]
    for index, (attributes, expected) in enumerate(cases):
        extra = (
            {"conversation": f"case-{index}"}
            if service == "codex_cli_rs"
            else {"message.id": f"store:{index + 2}"}
            if service == "mcode"
            else {"session.id": f"s-{index}"}
        )
        before = Counter(stored(fresh_db))
        post(client, service, record(**extra, **attributes))
        assert Counter(stored(fresh_db)) - before == Counter([expected]), attributes


def test_declared_provider_names_are_stored_as_is(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    # Codex built-in header, even with a contradicting provider_name.
    post(
        client,
        "codex_cli_rs",
        codex_start("OpenAI", conversation="named-1"),
        codex_record(conversation="named-1"),
        headers={"x-tokenage-provider": "ollama"},
    )
    # OpenCode declared name with a public host: name kept, host stored.
    post(
        client,
        "opencode",
        opencode_record(
            provider="local-llama",
            **{"tokenage.base_url_host": "gw.example.com", "session.id": "named-2"},
        ),
    )
    assert sorted(stored(fresh_db)) == sorted(
        [
            ("local-llama", "https://gw.example.com", "gw.example.com", "client"),
            ("ollama", None, None, None),
        ]
    )


def test_bare_provider_attribute_and_known_provider_with_host(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    post(
        client,
        "opencode",
        opencode_record(
            provider="openai", **{"tokenage.base_url_host": "api.openai.com"}
        ),
    )
    assert stored(fresh_db) == [
        ("openai", "https://api.openai.com", "openai", "client")
    ]


def test_claude_resource_attributes_fill_the_record(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    post(client, "claude-code", claude_record(), resource=_attrs(CLIENT_HOST))
    assert stored(fresh_db) == [GATEWAY]


def test_many_duplicate_resource_attributes_do_not_multiply(otlp_module):
    # Duplicated resource keys collapse to the first value before records are
    # expanded, so they cannot multiply per record; record values still win.
    dupes = (
        [{"key": "tokenage.provider", "value": {"stringValue": "custom"}}] * 2_000
        + [{"key": "tokenage.provider", "value": {"stringValue": "anthropic"}}] * 2_000
        + [{"key": "tokenage.base_url_host", "value": {"stringValue": "openrouter.ai"}}]
        * 2_000
    )
    body = {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": _attrs({"service.name": "claude-code"}) + dupes
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            claude_record(),
                            claude_record(**{"tokenage.provider": "anthropic"}),
                        ]
                    }
                ],
            }
        ]
    }
    records = list(otlp_module._iter_log_records(body))
    assert len(records) == 2
    for record, _, _ in records:
        keys = [attr["key"] for attr in record["attributes"]]
        assert keys.count("tokenage.provider") == 1
        assert keys.count("tokenage.base_url_host") == 1
    providers = [
        next(
            attr["value"]["stringValue"]
            for attr in record["attributes"]
            if attr["key"] == "tokenage.provider"
        )
        for record, _, _ in records
    ]
    assert providers == ["custom", "anthropic"]


def test_record_attributes_win_over_resource(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    post(
        client,
        "claude-code",
        claude_record(**{"tokenage.provider": "anthropic"}),
        resource=_attrs(CLIENT_HOST),
    )
    # The record's provider stays; the host it lacked comes from the resource.
    assert stored(fresh_db) == [
        ("anthropic", "https://openrouter.ai", "openrouter", "client")
    ]


@pytest.mark.parametrize(
    ("sent", "custom_base_url", "expected"),
    [
        ({"tokenage.provider": "anthropic"}, True, "custom"),
        (CLIENT_HOST, False, "anthropic"),
        ({"tokenage.provider": "local"}, False, "anthropic"),
        (CLIENT_HOST, True, "openrouter"),
    ],
)
def test_claude_cross_check(otlp_module, fresh_db, sent, custom_base_url, expected):
    client = _authed_client(otlp_module, fresh_db)
    post(
        client,
        "claude-code",
        claude_record(**sent, _bools={"anthropic.custom_base_url": custom_base_url}),
    )
    [(provider, base_url, _, _)] = stored(fresh_db)
    assert provider == expected
    assert (base_url is None) == (expected != "openrouter")


HEADERS = {"x-tokenage-provider": "custom", "x-tokenage-base-url-host": "openrouter.ai"}


def test_codex_headers(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    post(client, "codex_cli_rs", codex_record(), headers=HEADERS)
    assert stored(fresh_db) == [GATEWAY]


def test_provider_headers_apply_only_to_codex(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    post(client, "claude-code", claude_record(), headers=HEADERS)
    assert stored(fresh_db) == [("anthropic", None, None, None)]


def test_codex_invalid_headers_are_ignored(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    post(
        client,
        "codex_cli_rs",
        codex_record(),
        headers={
            "x-tokenage-provider": "x" * 65,
            "x-tokenage-base-url-host": "-bad-.example.com",
        },
    )
    assert stored(fresh_db) == [("openai", None, None, None)]


def test_codex_ip_literal_host_header_is_local(otlp_module, fresh_db):
    client = _authed_client(otlp_module, fresh_db)
    post(
        client,
        "codex_cli_rs",
        codex_record(),
        headers={"x-tokenage-provider": "custom", "x-tokenage-base-url-host": "::1"},
    )
    assert stored(fresh_db) == [("local", None, None, None)]


@pytest.mark.parametrize(
    ("header", "provider_name", "expected"),
    [
        # `openai` is sent only for the undeclared default; a non-openai
        # header is a declared name kept as-is. Codex says another
        # provider here, so the openai header is stale: custom.
        ("openai", "OpenRouter", ("custom", None, None, None)),
        ("openai", "OpenAI", ("openai", None, None, None)),
        # A custom header with provider_name openai is the undeclared
        # default with an `openai_base_url` override.
        (
            "custom",
            "OpenAI",
            ("example.com", "https://example.com", "example.com", "client"),
        ),
    ],
)
@pytest.mark.parametrize("source", ["codex", "traex"])
def test_codex_cross_check(
    otlp_module, fresh_db, source, header, provider_name, expected
):
    client = _authed_client(otlp_module, fresh_db)
    headers = {"x-tokenage-provider": header, "x-tokenage-source": source}
    if header == "custom":
        headers["x-tokenage-base-url-host"] = "example.com"
    post(
        client,
        "codex_cli_rs",
        codex_start(provider_name),
        codex_record(),
        headers=headers,
    )
    assert stored(fresh_db) == [expected]


def test_codex_prewarm_uses_session_effort(otlp_module, fresh_db):
    from src.database.models import Usage

    post(
        _authed_client(otlp_module, fresh_db),
        "codex_cli_rs",
        codex_start("OpenAI", reasoning_effort="medium"),
        codex_record(),
    )
    with Session(fresh_db.database_module.get_engine()) as db:
        assert db.scalars(select(Usage.effort)).one() == "medium"


@pytest.mark.parametrize(
    "resume,expected", [({}, "high"), ({"reasoning_effort": "low"}, "low")]
)
def test_codex_repeated_start_preserves_provider_and_effort(
    otlp_module, fresh_db, resume, expected
):
    from src.database.models import Usage

    post(
        _authed_client(otlp_module, fresh_db),
        "codex_cli_rs",
        codex_start("P", reasoning_effort="high"),
        codex_start(**resume),
        codex_record(),
        headers={"x-tokenage-provider": "openai"},
    )
    with Session(fresh_db.database_module.get_engine()) as db:
        assert db.execute(select(Usage.provider, Usage.effort)).one() == (
            "custom",
            expected,
        )


@pytest.mark.parametrize(
    "completion,expected",
    [
        ({}, "high"),
        ({"model_reasoning_effort": "low"}, "low"),
        ({"model_reasoning_effort": "unknown"}, "high"),  # Invalid levels are absent.
    ],
)
def test_codex_start_effort(otlp_module, fresh_db, completion, expected):
    from src.database.models import Usage

    post(
        _authed_client(otlp_module, fresh_db),
        "codex_cli_rs",
        codex_start("OpenAI", reasoning_effort=" HIGH "),
        codex_record(**completion),
        codex_record(conversation="without-start"),
        headers={"x-tokenage-source": "traex"},
    )
    with Session(fresh_db.database_module.get_engine()) as db:
        assert {row.session_id: row.effort for row in db.scalars(select(Usage))} == {
            "conv-1": expected,
            "without-start": None,
        }


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ({"stringValue": "OpenAI"}, True),
        ({"stringValue": 123}, False),  # Wrong type for its kind: dropped, no crash.
        ({"stringValue": True}, False),
        ({"intValue": "1"}, False),
        ({"stringValue": "x" * 129}, False),
    ],
)
def test_queue_keeps_only_well_typed_provider_name(otlp_module, value, kept):
    record = {"attributes": [{"key": "provider_name", "value": value}]}
    assert bool(otlp_module.sanitize_record(record)["attributes"]) is kept


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ({"boolValue": True}, True),
        ({"stringValue": "True"}, True),
        ({"stringValue": "false"}, True),
        ({"boolValue": 1}, False),
        ({"stringValue": 1}, False),
        ({"stringValue": "maybe"}, False),
    ],
)
def test_queue_keeps_only_a_real_custom_base_url_flag(otlp_module, value, kept):
    record = {"attributes": [{"key": "anthropic.custom_base_url", "value": value}]}
    assert bool(otlp_module.sanitize_record(record)["attributes"]) is kept


@pytest.mark.parametrize(
    "record_source,expected",
    [
        ({}, "traex"),
        ({"tokenage.source": "codex"}, "openai"),
        ({"tokenage.source": "invalid"}, "openai"),
    ],
)
def test_codex_source_record_then_resource_then_header(
    otlp_module, fresh_db, record_source, expected
):
    post(
        _authed_client(otlp_module, fresh_db),
        "codex_cli_rs",
        codex_record(**record_source),
        resource=_attrs({"tokenage.source": "traex"}),
        headers={"x-tokenage-source": "codex"},
    )
    assert stored(fresh_db) == [(expected, None, None, None)]


@pytest.mark.parametrize("source", ["codex", "traex"])
def test_codex_missing_model_uses_source(otlp_module, source):
    record = codex_record(model="", **{"tokenage.source": source})
    fields = otlp_module._extract_codex_fields(
        record, record["attributes"], "codex_cli_rs", user_id="user"
    )
    assert fields["model"] == f"{source}-unknown"


@pytest.mark.parametrize("source,result", [("codex", "traex"), ("traex", "codex")])
def test_late_codex_tool_result_across_sources(otlp_module, fresh_db, source, result):
    from src.database.models import ToolCall

    client = _authed_client(otlp_module, fresh_db)
    tool = {"conversation.id": "conv-1", "call_id": "call", "tool_name": "read"}
    post(
        client,
        "codex_cli_rs",
        {"attributes": _attrs({"event.name": "codex.tool_decision", **tool})},
        codex_record(),
        headers={"x-tokenage-source": source},
    )
    post(
        client,
        "codex_cli_rs",
        {
            "attributes": _attrs(
                {"event.name": "codex.tool_result", **tool, "duration_ms": 42}
            )
        },
        headers={"x-tokenage-source": result},
    )
    with Session(fresh_db.database_module.get_engine()) as db:
        call = db.scalars(select(ToolCall)).one()
        assert (call.client_source, call.duration_ms) == (source, 42)
