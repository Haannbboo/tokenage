"""Repro: claude-code tool rows permanently left with ``usage_id`` NULL.

Phase A of the issue #161 orphan-tool-row follow-up. Every test drives the real
ingest entry point: ``POST /v1/logs`` on the OTLP app, then the real queue
consumer (``tests.conftest.drain``). Nothing writes to the database directly.

Run the whole file:

    ./.venv/bin/python -m pytest tests/test_tool_call_usage_link.py -q

Run one case:

    ./.venv/bin/python -m pytest tests/test_tool_call_usage_link.py -q -k <name>

On e6a35b8 every test except ``test_in_order_turn_links_its_tools`` (the
control, which proves the harness links a well-formed turn) fails.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.conftest import drain, ingest_write

SESSION = "ses-161-repro"
PROMPT = "prompt-161-repro"
# Fixed record clock (ms): the events' own timestamps never depend on the runner.
T0_MS = 1_790_000_000_000


@pytest.fixture
def test_db(fresh_db):
    # Schema already initialized by fresh_db; truncation between tests.
    return fresh_db.db_path


@pytest.fixture(autouse=True)
def _whole_partition_per_pass(monkeypatch):
    """One drain must process the whole partition, whatever the runner speed."""
    monkeypatch.setattr("src.ingest_queue.PASS_SECONDS", 3600)
    monkeypatch.setattr("src.ingest_queue.SQLITE_PASS_SECONDS", 3600)


def _attrs(values: dict) -> list[dict]:
    return [
        {
            "key": key,
            "value": {"intValue" if isinstance(value, int) else "stringValue": value},
        }
        for key, value in values.items()
    ]


def _record(event_name: str, ts_ms: int = T0_MS, **attrs) -> dict:
    """A claude-code log record as the exporter sends it (prompt.id spans a turn)."""
    return {
        "attributes": _attrs(
            {
                "event.name": event_name,
                "session.id": SESSION,
                "prompt.id": PROMPT,
                **attrs,
            }
        ),
        "timeUnixNano": str(ts_ms * 1_000_000),
    }


def _api_request(
    ts_ms: int = T0_MS,
    prompt_attr: str | None = "prompt.id",
    prompt_value: str = PROMPT,
    **attrs,
) -> dict:
    """A ``claude_code.api_request`` record; *prompt_attr* names its prompt id key."""
    fields = {
        "event.name": "claude_code.api_request",
        "session.id": SESSION,
        "model": "claude-sonnet-4-5",
        "input_tokens": 1200,
        "output_tokens": 180,
        "cache_read_tokens": 4000,
        "cache_creation_tokens": 0,
        "duration_ms": 900,
        "status_code": 200,
        **attrs,
    }
    if prompt_attr is not None:
        fields[prompt_attr] = prompt_value
    return {"attributes": _attrs(fields), "timeUnixNano": str(ts_ms * 1_000_000)}


def _otlp_body(records: list[dict]) -> dict:
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": _attrs(
                        {"service.name": "claude-code", "session.id": SESSION}
                    )
                },
                "scopeLogs": [{"logRecords": records}],
            }
        ]
    }


@pytest.fixture
def ingest(otlp_module, fresh_db):
    """POST claude-code records to the collector and drain the ingest queue."""
    from src.auth.tokens import mint_token

    token, user = mint_token(
        "tool-link-161@example.com", kind="ingest", db_path=fresh_db.db_path
    )
    client = TestClient(otlp_module.app, headers={"x-tokenage-token": token})

    def post(records: list[dict], *, drain_queue: bool = True) -> dict:
        response = client.post("/v1/logs", json=_otlp_body(records))
        assert response.status_code == 200, response.text
        if drain_queue:
            drain()
        return response.json()

    return SimpleNamespace(
        post=post, user_id=user.id, db_path=fresh_db.db_path, module=otlp_module
    )


def _tool_row(ingest, tool_use_id: str):
    from src.database import get_engine

    with get_engine(ingest.db_path).connect() as conn:
        return conn.execute(
            text(
                "SELECT usage_id, session_id, duration_ms, tool_name"
                " FROM tool_calls WHERE tool_use_id = :id"
            ),
            {"id": f"{ingest.user_id}:{tool_use_id}"},
        ).one_or_none()


def _assert_linked_and_counted(
    ingest, tool_use_id: str, tool_name: str = "bash", *, session_counted: bool = True
):
    """The tool row must point at a usage row and be visible in the dashboard."""
    from src.database import get_engine
    from src.database.usage import summarize_tool_calls

    with get_engine(ingest.db_path).connect() as conn:
        usage_rows = conn.execute(
            text("SELECT count(*) FROM usage WHERE user_id = :u AND session_id = :s"),
            {"u": ingest.user_id, "s": SESSION},
        ).scalar_one()

    row = _tool_row(ingest, tool_use_id)
    assert row is not None, f"no tool_calls row for {tool_use_id}"
    # The production shape: the usage row exists, only the link is missing.
    assert usage_rows >= 1
    assert row.session_id == SESSION
    assert row.duration_ms is not None
    assert row.usage_id is not None, "tool row left with usage_id NULL"

    summary = summarize_tool_calls(user_id=ingest.user_id, db_path=ingest.db_path)
    assert {item["tool_name"]: item["count"] for item in summary} == {tool_name: 1}
    # The session page counts the same call exactly once. It counts nothing when
    # the tool row was written before its session row existed, because
    # upsert_session_from_tool_call returns early then (unchanged from main).
    assert _session_tools(ingest) == ({tool_name: 1} if session_counted else {})


def test_in_order_turn_links_its_tools(ingest):
    """Control: decision -> api_request -> result in one batch links and counts."""
    ingest.post(
        [
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_ok"),
            _api_request(),
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_ok",
                duration_ms=1200,
            ),
        ]
    )

    _assert_linked_and_counted(ingest, "toolu_ok")


def test_api_request_after_its_tool_result_still_links(ingest):
    """A delayed api_request batch must not orphan the tools of its own turn.

    The exporter sends the tool events first (or the api_request batch is
    retried after a 503 / queue-full), so the tool_result is ingested before
    the usage row it belongs to exists.
    """
    ingest.post(
        [
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_late"),
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_late",
                duration_ms=1200,
            ),
        ]
    )
    ingest.post([_api_request()])

    # The tool row is written before its session row exists, so the session page
    # cannot count it yet; the enrichment must not count it a second time.
    _assert_linked_and_counted(ingest, "toolu_late", session_counted=False)


@pytest.mark.parametrize("prompt_attr", ["prompt_id", None])
def test_api_request_prompt_id_spelling(ingest, prompt_attr):
    """``prompt_id`` is read like ``prompt.id``; no prompt id at all is not guessed.

    An api_request that carries the prompt id under the other spelling links its
    turn's tools. One that carries none can never be correlated, so its tool is
    written unlinked and counted once — the honest outcome, not a guess.
    """
    ingest.post(
        [
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_spell"),
            _api_request(prompt_attr=prompt_attr),
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_spell",
                duration_ms=1200,
            ),
        ]
    )

    if prompt_attr is None:
        row = _tool_row(ingest, "toolu_spell")
        assert row is not None
        assert row.usage_id is None
        assert row.session_id == SESSION
        assert _session_tools(ingest) == {"bash": 1}
    else:
        _assert_linked_and_counted(ingest, "toolu_spell")
        assert _session_tools(ingest) == {"bash": 1}


def test_lost_correlation_state_after_commit_still_links(ingest, monkeypatch):
    """A pass that commits and then loses its correlation state must re-link.

    The consumer commits the database, then flushes the correlation mappings,
    then acknowledges. When the flush fails (store outage, crash) the events are
    redelivered, ``record_usage`` reports the usage row as a repeat, and the
    tool link is never published again.
    """
    from src.database import get_engine
    from src.shared_state import StoreUnavailable, get_shared_state

    ingest.post(
        [
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_retry"),
            _api_request(),
        ],
        drain_queue=False,
    )

    store = get_shared_state()
    original_set = store.set

    def unavailable(*args, **kwargs):
        raise StoreUnavailable()

    monkeypatch.setattr(store, "set", unavailable)
    assert drain() == 0  # committed, correlation state lost, nothing acknowledged
    monkeypatch.setattr(store, "set", original_set)

    ingest.post(
        [
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_retry",
                duration_ms=1200,
            )
        ]
    )

    # The redelivered api_request was deduplicated, not inserted a second time.
    with get_engine(ingest.db_path).connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM usage")).scalar_one() == 1

    _assert_linked_and_counted(ingest, "toolu_retry")


def test_dropped_api_request_record_leaves_the_call_unlinked_but_counted(
    ingest, monkeypatch
):
    """A record dropped past otlp.max_records_per_request must not lose the call.

    The turn's api_request never reaches the parser and the next turn has a new
    prompt id, so nothing can ever link this tool: the row is written unlinked
    and the session counts it once, which is what origin/main did.
    """
    monkeypatch.setitem(
        ingest.module.CONFIG.get("otlp", {}), "max_records_per_request", 2
    )
    # A previous turn's request, so the session record exists when the tool lands.
    ingest.post(
        [_api_request(T0_MS - 60_000, input_tokens=700, prompt_value="prompt-prev")]
    )

    response = ingest.post(
        [
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_cap"),
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_cap",
                duration_ms=1200,
            ),
            _api_request(),
        ]
    )
    assert response["partialSuccess"]["rejectedLogRecords"] == 1

    # The next turn: a new prompt id, so this turn's buffered entry is not flushed.
    ingest.post(
        [_api_request(T0_MS + 60_000, input_tokens=1500, prompt_value="prompt-next")]
    )

    row = _tool_row(ingest, "toolu_cap")
    assert row is not None
    assert row.usage_id is None
    assert row.session_id == SESSION
    assert row.duration_ms == 1200
    assert _session_tools(ingest) == {"bash": 1}


def test_late_api_request_links_to_this_turn_not_the_previous_one(ingest):
    """A previous turn's request must not capture this turn's tool.

    Turn 1 records a request; turn 2's decision and result are ingested before
    turn 2's own api_request. Only turn 2's request may link the tool.
    """
    ingest.post(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-old")]
    )

    ingest.post(
        [
            _record(
                "tool_decision",
                T0_MS + 10,
                tool_name="Bash",
                tool_use_id="toolu_new",
                **{"prompt.id": "prompt-new"},
            ),
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_new",
                duration_ms=1200,
                **{"prompt.id": "prompt-new"},
            ),
        ]
    )
    # Written unlinked: no correlation for prompt-new yet, and no guessing.
    assert _tool_row(ingest, "toolu_new").usage_id is None

    ingest.post([_api_request(T0_MS, input_tokens=800, prompt_value="prompt-new")])

    previous, current = _usage_ids(ingest)
    assert _tool_row(ingest, "toolu_new").usage_id == current
    assert _session_tools(ingest) == {"bash": 1}


def test_slow_tool_result_after_last_usage_expires_is_linked(ingest, monkeypatch):
    """The two correlation maps share a 600 s TTL but are written at different times.

    ``_claude_last_usage`` is written by the api_request, the tool buffer by the
    later tool_decision, so a slow tool whose result lands after the usage
    mapping expired still finds its buffered decision and is written unlinked.
    """
    import src.shared_state as shared_state

    clock = {"now": T0_MS / 1000}
    monkeypatch.setattr(shared_state.time, "time", lambda: clock["now"])

    ingest.post(
        [
            _api_request(),
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_slow"),
        ]
    )

    clock["now"] += 300
    ingest.post([_record("tool_decision", tool_name="Read", tool_use_id="toolu_next")])

    clock["now"] += 301  # past _claude_last_usage, inside the tool buffer's TTL
    ingest.post(
        [
            _record(
                "tool_result",
                T0_MS + 600_000,
                tool_name="Bash",
                tool_use_id="toolu_slow",
                duration_ms=600_000,
            )
        ]
    )

    _assert_linked_and_counted(ingest, "toolu_slow")


def test_tool_result_after_both_mappings_expire_is_still_recorded(ingest, monkeypatch):
    """A tool slower than the 600 s correlation TTL must not vanish entirely."""
    import src.shared_state as shared_state

    clock = {"now": T0_MS / 1000}
    monkeypatch.setattr(shared_state.time, "time", lambda: clock["now"])

    ingest.post(
        [
            _api_request(),
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_gone"),
        ]
    )

    clock["now"] += 700
    ingest.post(
        [
            _record(
                "tool_result",
                T0_MS + 700_000,
                tool_name="Bash",
                tool_use_id="toolu_gone",
                duration_ms=700_000,
            )
        ]
    )

    _assert_linked_and_counted(ingest, "toolu_gone")


# === helpers for the session count and the usage rows of one test ===


def _usage_ids(ingest) -> list[str]:
    from src.database import get_engine

    with get_engine(ingest.db_path).connect() as conn:
        return [
            row[0] for row in conn.execute(text("SELECT id FROM usage ORDER BY ts, id"))
        ]


def _session_tools(ingest, session_id: str = SESSION) -> dict:
    """The session page's per-tool counter, which must count a call exactly once."""
    from src.database import get_engine

    with get_engine(ingest.db_path).connect() as conn:
        row = conn.execute(
            text("SELECT tool_calls_json FROM sessions WHERE session_id = :s"),
            {"s": session_id},
        ).one_or_none()
    return json.loads(row[0]) if row and row[0] else {}


def _tool_rows(db_path) -> dict:
    from src.database import get_engine

    with get_engine(db_path).connect() as conn:
        return {
            row[0]: row
            for row in conn.execute(
                text(
                    "SELECT tool_use_id, user_id, usage_id, session_id, duration_ms"
                    " FROM tool_calls"
                )
            )
        }


# === Round 2: a request may only claim what it could have produced ===


def test_long_approval_does_not_link_to_the_next_request(ingest, monkeypatch):
    """A tool that waited hours for permission must not be linked to a later request.

    Its own request's correlation has expired, so the row is written unlinked; the
    request that follows consumed the result rather than produced the tool.
    """
    import src.shared_state as shared_state

    clock = {"now": T0_MS / 1000}
    monkeypatch.setattr(shared_state.time, "time", lambda: clock["now"])
    ingest.post([_api_request(T0_MS)])

    clock["now"] += 7200  # user away 2 h with a permission prompt open
    decided = T0_MS + 7_200_000
    ingest.post(
        [
            _record(
                "tool_decision", decided, tool_name="Bash", tool_use_id="toolu_wait"
            ),
            _record(
                "tool_result",
                decided + 1000,
                tool_name="Bash",
                tool_use_id="toolu_wait",
                duration_ms=1000,
            ),
        ]
    )
    ingest.post([_api_request(decided + 3000, input_tokens=1300)])

    row = _tool_row(ingest, "toolu_wait")
    assert row is not None
    assert row.usage_id is None
    assert _session_tools(ingest) == {"bash": 1}


def test_lost_first_request_leaves_the_call_unlinked(ingest):
    """The next request of a prompt completed after the tool was decided."""
    ingest.post(
        [
            _record(
                "tool_decision", T0_MS + 100, tool_name="Bash", tool_use_id="toolu_1"
            ),
            _record(
                "tool_result",
                T0_MS + 1100,
                tool_name="Bash",
                tool_use_id="toolu_1",
                duration_ms=1000,
            ),
            _api_request(T0_MS + 3000, input_tokens=1300),
        ]
    )

    assert _tool_row(ingest, "toolu_1").usage_id is None


def test_late_redelivery_of_an_older_request_keeps_the_correlation(ingest):
    """A client retry of an already-accepted request must not move the pointer back."""
    first = _api_request(T0_MS)
    ingest.post(
        [
            first,
            _record(
                "tool_decision", T0_MS + 100, tool_name="Bash", tool_use_id="toolu_1"
            ),
            _record(
                "tool_result",
                T0_MS + 1100,
                tool_name="Bash",
                tool_use_id="toolu_1",
                duration_ms=1000,
            ),
            _api_request(T0_MS + 3000, input_tokens=1300),
        ]
    )
    ingest.post([first])  # the retry of the first batch lands late
    ingest.post(
        [
            _record(
                "tool_decision", T0_MS + 3100, tool_name="Read", tool_use_id="toolu_2"
            ),
            _record(
                "tool_result",
                T0_MS + 3200,
                tool_name="Read",
                tool_use_id="toolu_2",
                duration_ms=100,
            ),
        ]
    )

    _first, second = _usage_ids(ingest)
    assert _tool_row(ingest, "toolu_2").usage_id == second


def test_codex_redelivery_does_not_attach_the_next_requests_tools(
    otlp_module, fresh_db
):
    """A replayed Codex completion must not claim tools buffered for a later request."""
    from src.auth.tokens import mint_token

    token, _user = mint_token(
        "codex-161@example.com", kind="ingest", db_path=fresh_db.db_path
    )
    client = TestClient(otlp_module.app, headers={"x-tokenage-token": token})

    def post(records: list[dict]) -> None:
        body = {
            "resourceLogs": [
                {
                    "resource": {
                        "attributes": _attrs({"service.name": "codex_cli_rs"})
                    },
                    "scopeLogs": [{"logRecords": records}],
                }
            ]
        }
        assert client.post("/v1/logs", json=body).status_code == 200
        drain()

    completed = {
        "attributes": _attrs(
            {
                "event.name": "codex.sse_event",
                "event.kind": "response.completed",
                "conversation.id": "conv-161",
                "model": "gpt-5",
                "input_token_count": 100,
                "output_token_count": 20,
            }
        ),
        "timeUnixNano": str(T0_MS * 1_000_000),
    }
    post([completed])
    post(
        [
            {
                "attributes": _attrs(
                    {
                        "event.name": "codex.tool_decision",
                        "conversation.id": "conv-161",
                        "tool_name": "shell",
                        "call_id": "call-next",
                    }
                ),
                "timeUnixNano": str((T0_MS + 100) * 1_000_000),
            }
        ]
    )
    post([completed])  # the same completion again

    assert _tool_rows(fresh_db.db_path) == {}
