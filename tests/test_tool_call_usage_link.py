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

import itertools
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


def _otlp_body(records: list[dict], session_id: str = SESSION) -> dict:
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": _attrs(
                        {"service.name": "claude-code", "session.id": session_id}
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


def _assert_linked_and_counted(ingest, tool_use_id: str, tool_name: str = "bash"):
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
    # The session page counts the same call exactly once.
    assert _session_tools(ingest) == {tool_name: 1}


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


def test_tool_result_before_api_request_is_unlinked_and_counted_once(ingest):
    """An uncorrelated tool_result is written unlinked and stays unlinked.

    Without a prior api_request for this prompt, the tool cannot be causally
    attributed to a later request, so it is recorded with ``usage_id`` NULL and
    counted once on the session.
    """
    # An earlier turn establishes the session row; its different prompt id must
    # not capture this turn's tool either.
    ingest.post(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-prev")]
    )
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

    row = _tool_row(ingest, "toolu_late")
    assert row is not None
    assert row.usage_id is None
    assert row.session_id == SESSION
    assert row.duration_ms == 1200
    assert _session_tools(ingest) == {"bash": 1}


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
            _record("tool_decision", tool_name="Bash", tool_use_id="toolu_hour"),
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

    # Past _claude_last_usage's hour too: nothing links it, it is still kept.
    clock["now"] = T0_MS / 1000 + ingest.module.CLAUDE_LAST_USAGE_TTL_SECONDS + 1
    ingest.post(
        [
            _record(
                "tool_result",
                T0_MS + 3_601_000,
                tool_name="Bash",
                tool_use_id="toolu_hour",
                duration_ms=3_601_000,
            )
        ]
    )
    row = _tool_row(ingest, "toolu_hour")
    assert row is not None, "result after both mappings expired was dropped"
    assert row.usage_id is None
    assert (row.session_id, row.duration_ms) == (SESSION, 3_601_000)
    assert _session_tools(ingest) == {"bash": 2}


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


# === Option 1: proxy tool ids are scoped per user, and enrichment fills NULLs ===


@pytest.fixture
def both_paths(api_module, fresh_db):
    """The real proxy report endpoint and the real OTLP endpoint, one ingest token."""
    from src.auth.tokens import mint_token

    token, user = mint_token(
        "option1-161@example.com", kind="ingest", db_path=fresh_db.db_path
    )
    client = TestClient(api_module.app, headers={"x-tokenage-token": token})

    def proxy(**overrides) -> None:
        report = {
            "ts": T0_MS * 1000,
            "provider": "anthropic",
            "model": "claude-sonnet-4-5",
            "endpoint": "/v1/messages",
            "client_source": "claude",
            "prompt_tokens": 1200,
            "completion_tokens": 180,
            "cached_tokens": 4000,
            "total_tokens": 1380,
            "latency_ms": 900,
            "status": 200,
            "tool_calls": [{"tool_use_id": "toolu_1", "tool_name": "Bash"}],
            **overrides,
        }
        response = client.post("/ingest/v1/usage", json=report)
        assert response.status_code == 204, response.text
        drain()

    def otlp(records: list[dict]) -> None:
        response = client.post("/otlp/v1/logs", json=_otlp_body(records))
        assert response.status_code == 200, response.text
        drain()

    return SimpleNamespace(
        proxy=proxy,
        otlp=otlp,
        user_id=user.id,
        db_path=fresh_db.db_path,
        client=client,
        token=token,
    )


def _otlp_turn(tool_use_id: str = "toolu_1", ts_ms: int = T0_MS) -> list[dict]:
    """The claude events of one turn whose api_request matches the proxy report."""
    return [
        _record("tool_decision", ts_ms, tool_name="Bash", tool_use_id=tool_use_id),
        _api_request(ts_ms, input_tokens=800, cache_read_tokens=400),
        _record(
            "tool_result",
            ts_ms + 1200,
            tool_name="Bash",
            tool_use_id=tool_use_id,
            duration_ms=1200,
        ),
    ]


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


def test_proxy_first_then_otlp_keeps_one_enriched_row(both_paths):
    """One request seen by both paths: one tool row, enriched from the OTLP side."""
    both_paths.proxy()
    rows = _tool_rows(both_paths.db_path)
    assert list(rows) == [f"{both_paths.user_id}:toolu_1"]
    assert rows[f"{both_paths.user_id}:toolu_1"].session_id is None

    both_paths.otlp(_otlp_turn())

    rows = _tool_rows(both_paths.db_path)
    assert list(rows) == [f"{both_paths.user_id}:toolu_1"]
    row = rows[f"{both_paths.user_id}:toolu_1"]
    assert row.session_id == SESSION
    assert row.duration_ms == 1200
    assert row.usage_id is not None
    assert _session_tools(both_paths) == {"bash": 1}


def test_proxy_first_then_otlp_tool_result_enriches_duration_and_session(both_paths):
    """A proxy-first row still gets duration_ms and session_id from OTLP tool_result."""
    # Establish the session row so session tool counting is exercised too.
    both_paths.otlp(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-prev")]
    )
    both_paths.proxy()
    scoped = f"{both_paths.user_id}:toolu_1"
    proxy_row = _tool_rows(both_paths.db_path)[scoped]
    assert proxy_row.usage_id is not None
    assert proxy_row.session_id is None
    assert proxy_row.duration_ms is None

    # Only the OTLP tool_result arrives (no api_request for this prompt):
    # enrich_usage_id=False keeps proxy's usage_id and still fills session/duration.
    both_paths.otlp(
        [
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_1",
                duration_ms=1200,
            )
        ]
    )

    row = _tool_rows(both_paths.db_path)[scoped]
    assert row.usage_id == proxy_row.usage_id
    assert row.session_id == SESSION
    assert row.duration_ms == 1200
    assert _session_tools(both_paths) == {"bash": 1}


def test_otlp_first_then_proxy_keeps_one_row(both_paths):
    both_paths.otlp(_otlp_turn())
    both_paths.proxy()

    rows = _tool_rows(both_paths.db_path)
    assert list(rows) == [f"{both_paths.user_id}:toolu_1"]
    row = rows[f"{both_paths.user_id}:toolu_1"]
    assert row.session_id == SESSION
    assert row.duration_ms == 1200
    assert row.usage_id is not None
    assert _session_tools(both_paths) == {"bash": 1}


def test_two_users_with_the_same_proxy_id_both_keep_their_row(api_module, fresh_db):
    from src.auth.tokens import mint_token

    ids = []
    for email in ("scoped-a@example.com", "scoped-b@example.com"):
        token, user = mint_token(email, kind="ingest", db_path=fresh_db.db_path)
        report = {
            "provider": "anthropic",
            "model": "test-model",
            "endpoint": "/v1/messages",
            "client_source": "claude",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "tool_calls": [{"tool_use_id": "call_0", "tool_name": "Bash"}],
        }
        response = TestClient(api_module.app, headers={"x-tokenage-token": token}).post(
            "/ingest/v1/usage", json=report
        )
        assert response.status_code == 204
        drain()
        ids.append(user.id)

    assert set(_tool_rows(fresh_db.db_path)) == {f"{uid}:call_0" for uid in ids}


def test_crafted_other_users_scoped_id_does_not_pre_empt_it(api_module, fresh_db):
    from src.auth.tokens import mint_token

    victim_token, victim = mint_token(
        "victim-161@example.com", kind="ingest", db_path=fresh_db.db_path
    )
    attacker_token, attacker = mint_token(
        "attacker-161@example.com", kind="ingest", db_path=fresh_db.db_path
    )
    base = {
        "provider": "anthropic",
        "model": "test-model",
        "endpoint": "/v1/messages",
        "client_source": "claude",
        "prompt_tokens": 10,
        "completion_tokens": 5,
    }
    victim_client = TestClient(
        api_module.app, headers={"x-tokenage-token": victim_token}
    )
    assert (
        victim_client.post(
            "/ingest/v1/usage",
            json={
                **base,
                "tool_calls": [{"tool_use_id": "toolu_victim", "tool_name": "Bash"}],
            },
        ).status_code
        == 204
    )
    drain()
    assert (
        TestClient(api_module.app, headers={"x-tokenage-token": attacker_token})
        .post(
            "/ingest/v1/usage",
            json={
                **base,
                "tool_calls": [
                    {
                        "tool_use_id": f"{victim.id}:toolu_victim",
                        "tool_name": "Bash",
                    }
                ],
            },
        )
        .status_code
        == 204
    )
    drain()

    rows = _tool_rows(fresh_db.db_path)
    assert set(rows) == {
        f"{victim.id}:toolu_victim",
        f"{attacker.id}:{victim.id}:toolu_victim",
    }
    assert rows[f"{victim.id}:toolu_victim"].user_id == victim.id


def test_enrichment_never_writes_null_over_a_value(test_db):
    """A redelivery that knows less must not erase what the other path recorded."""
    from src.database import get_engine
    from src.database.models import SessionRecord, ToolCall
    from src.recorder import record_tool_call, record_usage

    usage = ingest_write(
        record_usage,
        device_id="test-device",
        provider="anthropic",
        model="claude-sonnet-4-5",
        endpoint="/v1/messages",
        session_id="enrich-session",
        prompt_tokens=10,
        completion_tokens=5,
        status=200,
        db_path=test_db,
        user_id="test-user",
    )
    assert usage is not None
    for fields in (
        {"usage_id": usage.id, "session_id": "enrich-session", "duration_ms": 1200},
        {"usage_id": None, "session_id": None, "duration_ms": None},
    ):
        ingest_write(
            record_tool_call,
            tool_use_id="toolu_enrich",
            tool_name="Bash",
            client_source="claude-code",
            ts=usage.ts // 1000,
            db_path=test_db,
            user_id="test-user",
            **fields,
        )

    with Session(get_engine(test_db)) as session:
        row = session.get(ToolCall, "toolu_enrich")
        assert (row.usage_id, row.session_id, row.duration_ms) == (
            usage.id,
            "enrich-session",
            1200,
        )
        record = session.get(SessionRecord, "enrich-session")
        assert record is not None
        assert json.loads(record.tool_calls_json) == {"bash": 1}


def test_racing_writer_loses_the_primary_key_and_still_enriches(test_db, monkeypatch):
    """A concurrent writer that wins the PK must not cost the loser its data.

    The proxy inserted the scoped row first (no session, no duration) and the
    OTLP insert hit the primary key: the row has to end up enriched, with the
    session counted once.
    """
    from src.database import get_engine
    from src.database.models import SessionRecord, ToolCall
    from src.recorder import record_tool_call, record_usage

    usage = ingest_write(
        record_usage,
        device_id="test-device",
        provider="anthropic",
        model="claude-sonnet-4-5",
        endpoint="/v1/messages",
        session_id="race-session",
        prompt_tokens=10,
        completion_tokens=5,
        status=200,
        db_path=test_db,
        user_id="test-user",
    )
    assert usage is not None
    ingest_write(
        record_tool_call,
        tool_use_id="toolu_race",
        usage_id=usage.id,
        tool_name="Bash",
        client_source="claude",
        ts=usage.ts // 1000,
        db_path=test_db,
        user_id="test-user",
    )

    with Session(get_engine(test_db)) as session:
        # The loser's pre-check misses the winner's row, so its insert runs and
        # raises IntegrityError; the re-read after that must find it.
        real_get = session.get
        blind = {"first": True}

        def get(entity, ident, **kwargs):
            if entity is ToolCall and blind["first"]:
                blind["first"] = False
                return None
            return real_get(entity, ident, **kwargs)

        monkeypatch.setattr(session, "get", get)
        record_tool_call(
            tool_use_id="toolu_race",
            usage_id=usage.id,
            session_id="race-session",
            tool_name="Bash",
            client_source="claude-code",
            duration_ms=1200,
            ts=usage.ts // 1000,
            user_id="test-user",
            session=session,
        )
        session.commit()
        monkeypatch.undo()

        row = session.get(ToolCall, "toolu_race")
        assert (row.usage_id, row.session_id, row.duration_ms) == (
            usage.id,
            "race-session",
            1200,
        )
        record = session.get(SessionRecord, "race-session")
        assert record is not None
        assert json.loads(record.tool_calls_json) == {"bash": 1}


def test_link_never_replaces_a_usage_id_its_session_has_not_seen(test_db):
    """link_tool_call is one conditional UPDATE, not a read of a cached copy.

    The row is loaded unlinked, then another writer links it behind the ORM's back
    (another node, or the proxy's upsert). The stale copy must not win.
    """
    from sqlalchemy import update

    from src.database import get_engine
    from src.database.models import ToolCall
    from src.recorder import link_tool_call, record_tool_call, record_usage

    usages = [
        ingest_write(
            record_usage,
            device_id="test-device",
            provider="anthropic",
            model="claude-sonnet-4-5",
            endpoint="/v1/messages",
            session_id="link-session",
            prompt_tokens=prompt_tokens,
            completion_tokens=5,
            status=200,
            db_path=test_db,
            user_id="test-user",
        )
        for prompt_tokens in (10, 20)
    ]
    first, other = (usage.id for usage in usages)
    ingest_write(
        record_tool_call,
        tool_use_id="toolu_link",
        session_id="link-session",
        tool_name="Bash",
        client_source="claude-code",
        ts=usages[0].ts // 1000,
        db_path=test_db,
        user_id="test-user",
    )

    with Session(get_engine(test_db)) as session:
        stale = session.get(ToolCall, "toolu_link")  # held: the map is weak
        assert stale.usage_id is None
        session.execute(
            update(ToolCall)
            .where(ToolCall.tool_use_id == "toolu_link")
            .values(usage_id=other)
            .execution_options(synchronize_session=False)
        )
        link_tool_call(
            tool_use_id="toolu_link",
            usage_id=first,
            session_id="link-session",
            user_id="test-user",
            session=session,
        )
        session.commit()
        assert session.get(ToolCall, "toolu_link").usage_id == other


def test_link_fills_a_missing_session_and_counts_it_once(test_db):
    """A row recorded without a session gets its request's session, counted once."""
    from src.database import get_engine
    from src.database.models import SessionRecord, ToolCall
    from src.recorder import link_tool_call, record_tool_call, record_usage

    ingest_write(
        record_tool_call,
        tool_use_id="toolu_nosession",
        tool_name="Bash",
        client_source="claude-code",
        ts=T0_MS,
        db_path=test_db,
        user_id="test-user",
    )
    usage = ingest_write(
        record_usage,
        device_id="test-device",
        provider="anthropic",
        model="claude-sonnet-4-5",
        endpoint="/v1/messages",
        session_id="fill-session",
        prompt_tokens=10,
        completion_tokens=5,
        status=200,
        db_path=test_db,
        user_id="test-user",
    )
    for _ in range(2):  # a redelivered link changes nothing
        ingest_write(
            link_tool_call,
            tool_use_id="toolu_nosession",
            usage_id=usage.id,
            session_id="fill-session",
            user_id="test-user",
            db_path=test_db,
        )

    with Session(get_engine(test_db)) as session:
        row = session.get(ToolCall, "toolu_nosession")
        assert (row.usage_id, row.session_id) == (usage.id, "fill-session")
        record = session.get(SessionRecord, "fill-session")
        assert json.loads(record.tool_calls_json) == {"bash": 1}


def test_enrichment_fills_only_while_null_and_counts_only_its_own_fill(test_db):
    """record_tool_call enriches with conditional UPDATEs, not a cached read.

    The row is loaded without a session or duration, then another worker (a
    redelivery after a lease expired) fills both behind the ORM's back. The stale
    copy must neither overwrite the duration nor count the session again.
    """
    from sqlalchemy import update

    from src.database import get_engine
    from src.database.models import SessionRecord, ToolCall
    from src.recorder import record_tool_call, record_usage

    ingest_write(
        record_usage,
        device_id="test-device",
        provider="anthropic",
        model="claude-sonnet-4-5",
        endpoint="/v1/messages",
        session_id="enrich-session",
        prompt_tokens=10,
        completion_tokens=5,
        status=200,
        db_path=test_db,
        user_id="test-user",
    )
    ingest_write(
        record_tool_call,
        tool_use_id="toolu_enrich",
        tool_name="Bash",
        client_source="claude-code",
        ts=T0_MS,
        db_path=test_db,
        user_id="test-user",
    )

    with Session(get_engine(test_db)) as session:
        stale = session.get(ToolCall, "toolu_enrich")  # held: the map is weak
        assert (stale.session_id, stale.duration_ms) == (None, None)
        session.execute(
            update(ToolCall)
            .where(ToolCall.tool_use_id == "toolu_enrich")
            .values(session_id="enrich-session", duration_ms=50)
            .execution_options(synchronize_session=False)
        )
        inserted = record_tool_call(
            tool_use_id="toolu_enrich",
            session_id="enrich-session",
            tool_name="Bash",
            duration_ms=999,
            user_id="test-user",
            client_source="claude-code",
            ts=T0_MS,
            session=session,
        )
        session.commit()
        assert inserted is False
        row = session.get(ToolCall, "toolu_enrich")
        assert (row.session_id, row.duration_ms) == ("enrich-session", 50)
        record = session.get(SessionRecord, "enrich-session")
        assert json.loads(record.tool_calls_json or "{}") == {}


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
    assert _tool_row(ingest, "toolu_1").usage_id == _first
    assert _tool_row(ingest, "toolu_2").usage_id == second
    assert _session_tools(ingest) == {"bash": 1, "read": 1}


def test_late_redelivery_in_the_same_millisecond_keeps_the_newer_request(ingest):
    """Request order compares full event times, not times truncated to ms."""

    def at_us(record: dict, ts_us: int) -> dict:
        record["timeUnixNano"] = str(ts_us * 1000)
        return record

    first = at_us(_api_request(input_tokens=1301), T0_MS * 1000 + 100)
    second = at_us(_api_request(input_tokens=1302), T0_MS * 1000 + 900)
    ingest.post([first, second])
    ingest.post([first])  # the retry of the older request lands late
    ingest.post(
        [
            _record(
                "tool_decision", T0_MS + 100, tool_name="Bash", tool_use_id="toolu_us"
            ),
            _record(
                "tool_result",
                T0_MS + 200,
                tool_name="Bash",
                tool_use_id="toolu_us",
                duration_ms=100,
            ),
        ]
    )

    _first, newer = _usage_ids(ingest)
    assert _tool_row(ingest, "toolu_us").usage_id == newer


def test_duplicate_tool_ids_in_one_proxy_report_keep_the_usage_row(both_paths):
    """Postgres refuses an upsert that touches one row twice; the report must survive."""
    both_paths.proxy(
        tool_calls=[
            {"tool_use_id": "call_dup", "tool_name": "Bash"},
            {"tool_use_id": "call_dup", "tool_name": "Read"},
        ]
    )

    scoped = f"{both_paths.user_id}:call_dup"
    assert list(_tool_rows(both_paths.db_path)) == [scoped]
    assert _tool_row(both_paths, "call_dup").tool_name == "bash"
    assert len(_usage_ids(both_paths)) == 1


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


# === Round 3: redeliveries and out-of-order requests never produce a wrong link ===


def _turn_tool(tid: str, decided: int, dur: int, name: str = "Bash") -> list[dict]:
    return [
        _record("tool_decision", decided, tool_name=name, tool_use_id=tid),
        _record(
            "tool_result",
            decided + dur,
            tool_name=name,
            tool_use_id=tid,
            duration_ms=dur,
        ),
    ]


def test_redelivered_tool_batch_after_long_approval_stays_unlinked(ingest, monkeypatch):
    """Scenario H: retrying [tool_decision, tool_result] after R2 must not link to R2."""
    import src.shared_state as shared_state

    clock = {"now": T0_MS / 1000}
    monkeypatch.setattr(shared_state.time, "time", lambda: clock["now"])
    ingest.post([_api_request(T0_MS)])

    clock["now"] += 7200
    t = T0_MS + 7_200_000
    tool_batch = _turn_tool("toolu_wait", t, 1000)
    ingest.post(tool_batch)
    ingest.post([_api_request(t + 3000, input_tokens=1300)])
    assert _tool_row(ingest, "toolu_wait").usage_id is None

    ingest.post(tool_batch)  # client retry of the full tool batch lands after R2

    row = _tool_row(ingest, "toolu_wait")
    assert row is not None
    assert row.usage_id is None
    assert _session_tools(ingest) == {"bash": 1}


def test_redelivered_result_after_buffer_expiry_stays_unlinked(ingest, monkeypatch):
    """Scenario H3: synthesized entry after buffer expiry must not link to a later R2."""
    import src.shared_state as shared_state

    clock = {"now": T0_MS / 1000}
    monkeypatch.setattr(shared_state.time, "time", lambda: clock["now"])
    ingest.post(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-prev")]
    )
    tool_batch = _turn_tool("toolu_1", T0_MS + 100, 1000)
    ingest.post(tool_batch + [_api_request(T0_MS + 3000, input_tokens=1300)])
    assert _tool_row(ingest, "toolu_1").usage_id is None

    clock["now"] += 700
    ingest.post([tool_batch[1]])

    row = _tool_row(ingest, "toolu_1")
    assert row is not None
    assert row.usage_id is None
    assert _session_tools(ingest) == {"bash": 1}


def test_synthesized_result_after_later_request_is_written_unlinked(ingest):
    """A first-delivery tool_result without a decision must not link to a later request."""
    ingest.post([_api_request(T0_MS + 3000, input_tokens=1300)])
    ingest.post(
        [
            _record(
                "tool_result",
                T0_MS + 1100,
                tool_name="Bash",
                tool_use_id="toolu_synth_late",
                duration_ms=1000,
            )
        ]
    )

    row = _tool_row(ingest, "toolu_synth_late")
    assert row is not None
    assert row.usage_id is None
    assert _session_tools(ingest) == {"bash": 1}


def test_older_late_request_does_not_claim_later_requests_tool(ingest):
    """Scenario F: R1 and R2 both arrive after T1 and T2; no wrong link is stored."""
    ingest.post(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-prev")]
    )
    ingest.post(
        _turn_tool("toolu_1", T0_MS + 100, 1000)
        + _turn_tool("toolu_2", T0_MS + 5100, 1000, name="Read")
    )
    ingest.post([_api_request(T0_MS), _api_request(T0_MS + 5000, input_tokens=1300)])

    _prev, r1, r2 = _usage_ids(ingest)
    t1 = _tool_row(ingest, "toolu_1")
    t2 = _tool_row(ingest, "toolu_2")
    assert t1 is not None and t1.usage_id in (None, r1)
    assert t2 is not None and t2.usage_id in (None, r2)
    assert _session_tools(ingest) == {"bash": 1, "read": 1}


def test_older_late_request_does_not_claim_later_requests_tool_across_batches(ingest):
    """Scenario G: same as F with each event in its own pass; T2 never links to R1."""
    ingest.post(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-prev")]
    )
    for rec in _turn_tool("toolu_1", T0_MS + 100, 1000) + _turn_tool(
        "toolu_2", T0_MS + 5100, 1000, name="Read"
    ):
        ingest.post([rec])
    ingest.post([_api_request(T0_MS)])
    ingest.post([_api_request(T0_MS + 5000, input_tokens=1300)])

    _prev, r1, r2 = _usage_ids(ingest)
    t1 = _tool_row(ingest, "toolu_1")
    t2 = _tool_row(ingest, "toolu_2")
    assert t1 is not None and t1.usage_id in (None, r1)
    assert t2 is not None and t2.usage_id in (None, r2)
    assert _session_tools(ingest) == {"bash": 1, "read": 1}


# === Round 4: an unlinked row stays unlinked on every OTLP path ===


def test_retried_decision_does_not_link_an_unlinked_row_to_a_later_request(ingest):
    """Scenario S1: the decision batch is retried after R1; R2's flush must not link T1."""
    decision = _record(
        "tool_decision", T0_MS + 500, tool_name="Bash", tool_use_id="toolu_1"
    )
    ingest.post([decision])
    ingest.post(
        [
            _record(
                "tool_result",
                T0_MS + 700,
                tool_name="Bash",
                tool_use_id="toolu_1",
                duration_ms=200,
            )
        ]
    )
    ingest.post([_api_request(T0_MS + 1000)])  # R1, which produced T1
    ingest.post([decision])  # client retry lands late
    ingest.post([_api_request(T0_MS + 10_000, input_tokens=1300)])  # R2

    r1, r2 = _usage_ids(ingest)
    row = _tool_row(ingest, "toolu_1")
    assert row is not None and row.usage_id in (None, r1)


def test_decision_after_its_result_does_not_link_to_a_later_request(ingest):
    """Scenario S2: the result is exported before its decision; same flush path."""
    ingest.post(
        [
            _record(
                "tool_result",
                T0_MS + 700,
                tool_name="Bash",
                tool_use_id="toolu_1",
                duration_ms=200,
            )
        ]
    )
    ingest.post([_api_request(T0_MS + 1000)])  # R1
    ingest.post(
        [_record("tool_decision", T0_MS + 500, tool_name="Bash", tool_use_id="toolu_1")]
    )
    ingest.post([_api_request(T0_MS + 10_000, input_tokens=1300)])  # R2

    r1, r2 = _usage_ids(ingest)
    row = _tool_row(ingest, "toolu_1")
    assert row is not None and row.usage_id in (None, r1)


# === Round 4b: the proxy's tool ids link an unlinked row on both proxy paths ===


def _usage_ids_at(db_path, ts_ms: int) -> list[str]:
    from src.database import get_engine

    with get_engine(db_path).connect() as conn:
        return [
            row[0]
            for row in conn.execute(
                text("SELECT id FROM usage WHERE ts = :ts"), {"ts": ts_ms * 1000}
            )
        ]


def _unlinked_otlp_tool() -> list[dict]:
    """decision + result with no api_request yet: written unlinked (C1)."""
    return [
        _record("tool_decision", T0_MS, tool_name="Bash", tool_use_id="toolu_1"),
        _record(
            "tool_result",
            T0_MS + 1200,
            tool_name="Bash",
            tool_use_id="toolu_1",
            duration_ms=1200,
        ),
    ]


def test_proxy_report_merged_into_otlp_usage_links_the_unlinked_tool(both_paths):
    """C1 row, then the proxy report merges into its OTLP usage row: it gets linked."""
    both_paths.otlp(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-prev")]
    )
    both_paths.otlp(_unlinked_otlp_tool())
    both_paths.otlp([_api_request(T0_MS, input_tokens=800, cache_read_tokens=400)])
    scoped = f"{both_paths.user_id}:toolu_1"
    assert _tool_rows(both_paths.db_path)[scoped].usage_id is None

    both_paths.proxy(cached_tokens=400)  # same shape: merges into the OTLP row

    (usage_id,) = _usage_ids_at(both_paths.db_path, T0_MS)
    rows = _tool_rows(both_paths.db_path)
    assert list(rows) == [scoped]
    assert rows[scoped].usage_id == usage_id
    assert rows[scoped].session_id == SESSION
    assert rows[scoped].duration_ms == 1200
    assert _session_tools(both_paths) == {"bash": 1}


def test_proxy_report_first_then_unlinked_otlp_tool_converges(both_paths):
    """Proxy first (fresh row), then the same C1 order on OTLP: one linked row."""
    both_paths.otlp(
        [_api_request(T0_MS - 30_000, input_tokens=700, prompt_value="prompt-prev")]
    )
    both_paths.proxy(cached_tokens=400)  # same shape as the api_request below
    both_paths.otlp(_unlinked_otlp_tool())
    both_paths.otlp([_api_request(T0_MS, input_tokens=800, cache_read_tokens=400)])

    (usage_id,) = _usage_ids_at(both_paths.db_path, T0_MS)
    scoped = f"{both_paths.user_id}:toolu_1"
    rows = _tool_rows(both_paths.db_path)
    assert list(rows) == [scoped]
    assert rows[scoped].usage_id == usage_id
    assert rows[scoped].session_id == SESSION
    assert rows[scoped].duration_ms == 1200
    assert _session_tools(both_paths) == {"bash": 1}


# === Claude Code >= 2.1.310: tool events name their request (request_id) ===
#
# The orders below are replayed from captured Claude Code 2.1.337 sessions
# (metadata only). The api_request is logged when its stream ends, so tools
# usually start, and can finish, before it.


def _req_tool(
    event: str,
    request_id: str,
    tool_use_id: str,
    ts_ms: int,
    tool_name: str = "Bash",
    **attrs,
) -> dict:
    return _record(
        event,
        ts_ms,
        tool_name=tool_name,
        tool_use_id=tool_use_id,
        request_id=request_id,
        **attrs,
    )


def _req_result(request_id: str, tool_use_id: str, ts_ms: int, **attrs) -> dict:
    return _req_tool(
        "tool_result", request_id, tool_use_id, ts_ms, duration_ms=100, **attrs
    )


_REQ_INPUT_TOKENS = itertools.count(1000)


def _req_api(request_id: str, ts_ms: int, **attrs) -> dict:
    # A distinct token count per request keeps same-shape deduplication out of it.
    attrs.setdefault("input_tokens", next(_REQ_INPUT_TOKENS))
    return _api_request(
        ts_ms,
        prompt_value=attrs.pop("prompt.id", PROMPT),
        request_id=request_id,
        **attrs,
    )


def _post(ingest, records: list[dict], batched: bool) -> None:
    """One batch, or one batch (and consumer pass) per event."""
    if batched:
        ingest.post(records)
    else:
        for record in records:
            ingest.post([record])


def _warm_session(ingest) -> None:
    """An earlier request, so the session row exists when the tools land."""
    ingest.post([_req_api("req_warm", T0_MS - 60_000, input_tokens=700)])


def _usage_at(ingest, ts_ms: int) -> str:
    (usage_id,) = _usage_ids_at(ingest.db_path, ts_ms)
    return usage_id


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("batched", [True, False])
def test_request_id_links_sequential_tools_to_their_own_request(ingest, batched, warm):
    """(a) Each decision arrives before its own api_request, its result after."""
    if warm:
        _warm_session(ingest)
    records = []
    for index, tool in enumerate(["Read", "Bash", "Read"]):
        start = T0_MS + index * 10_000
        request_id = f"req_seq_{index}"
        records += [
            _req_tool("tool_decision", request_id, f"toolu_seq_{index}", start, tool),
            _req_api(request_id, start + 2000),
            _req_result(request_id, f"toolu_seq_{index}", start + 2100, tool_name=tool),
        ]
    records.append(_req_api("req_seq_final", T0_MS + 40_000))
    _post(ingest, records, batched)

    for index in range(3):
        row = _tool_row(ingest, f"toolu_seq_{index}")
        assert row.usage_id == _usage_at(ingest, T0_MS + index * 10_000 + 2000)
        assert row.duration_ms == 100
        assert row.session_id == SESSION
    assert _session_tools(ingest) == {"read": 2, "bash": 1}


@pytest.mark.parametrize("batched", [True, False])
def test_request_id_links_parallel_tools_finished_before_their_request(ingest, batched):
    """(b) Two of three parallel tools finish before their api_request is logged."""
    # The previous request of the same prompt: prompt.id + timing would pick it.
    ingest.post([_req_api("req_prev", T0_MS - 5000)])
    req = "req_parallel"
    _post(
        ingest,
        [
            _req_tool("tool_decision", req, "toolu_p1", T0_MS, "Read"),
            _req_result(req, "toolu_p1", T0_MS + 100, tool_name="Read"),
            _req_tool("tool_decision", req, "toolu_p2", T0_MS + 200, "Read"),
            _req_result(req, "toolu_p2", T0_MS + 300, tool_name="Read"),
            _req_tool("tool_decision", req, "toolu_p3", T0_MS + 400, "Read"),
            _req_api(req, T0_MS + 4500),
            _req_result(req, "toolu_p3", T0_MS + 4600, tool_name="Read"),
        ],
        batched,
    )

    usage_id = _usage_at(ingest, T0_MS + 4500)
    for tool_use_id in ("toolu_p1", "toolu_p2", "toolu_p3"):
        row = _tool_row(ingest, tool_use_id)
        assert row.usage_id == usage_id
        assert row.duration_ms == 100
    assert _session_tools(ingest) == {"read": 3}


def test_request_id_links_agent_result_after_subagent_to_main_request(ingest):
    """(c) The Agent tool's result follows its sub-agent's requests, same prompt."""
    sub = {"agent_id": "agent-sub-1"}
    ingest.post(
        [
            _req_tool("tool_decision", "req_main", "toolu_agent", T0_MS + 500, "Agent"),
            _req_api("req_main", T0_MS + 1000),
            _req_tool(
                "tool_decision",
                "req_sub_1",
                "toolu_sub_read",
                T0_MS + 2000,
                "Read",
                **sub,
            ),
            _req_api("req_sub_1", T0_MS + 3000, **sub),
            _req_result(
                "req_sub_1", "toolu_sub_read", T0_MS + 3100, tool_name="Read", **sub
            ),
            _req_api("req_sub_final", T0_MS + 5000, **sub),
            _req_result("req_main", "toolu_agent", T0_MS + 6000, tool_name="Agent"),
        ]
    )

    assert _tool_row(ingest, "toolu_agent").usage_id == _usage_at(ingest, T0_MS + 1000)
    assert _tool_row(ingest, "toolu_sub_read").usage_id == _usage_at(
        ingest, T0_MS + 3000
    )
    assert _session_tools(ingest) == {"agent": 1, "read": 1}


def test_request_id_holds_when_prompt_id_changes_mid_request(ingest):
    """(c2) An async sub-agent's completion starts a new prompt.id mid-request."""
    old, new = {"prompt.id": "prompt-old"}, {"prompt.id": "prompt-new"}
    ingest.post(
        [
            # Another request of the old prompt ends first: a prompt-keyed guess.
            _req_api("req_other", T0_MS, **old),
            _req_tool("tool_decision", "req_h", "toolu_h_bash", T0_MS + 1000, **old),
            _req_result("req_h", "toolu_h_bash", T0_MS + 1100, **new),
            _req_tool(
                "tool_decision", "req_h", "toolu_h_agent", T0_MS + 1200, "Agent", **new
            ),
            _req_api("req_h", T0_MS + 2000, **new),
            _req_result(
                "req_h", "toolu_h_agent", T0_MS + 9000, tool_name="Agent", **new
            ),
        ]
    )

    usage_id = _usage_at(ingest, T0_MS + 2000)
    assert _tool_row(ingest, "toolu_h_bash").usage_id == usage_id
    assert _tool_row(ingest, "toolu_h_agent").usage_id == usage_id
    assert _session_tools(ingest) == {"bash": 1, "agent": 1}


def test_request_id_without_api_request_leaves_the_tool_recorded_unlinked(ingest):
    """An aborted or refused request never logs an api_request: the tool stays."""
    ingest.post(
        [
            _req_tool("tool_decision", "req_aborted", "toolu_aborted", T0_MS),
            _req_result("req_aborted", "toolu_aborted", T0_MS + 100),
        ]
    )
    # The retry is a new request; it must not claim the aborted one's tool.
    ingest.post([_req_api("req_retry", T0_MS + 5000)])

    row = _tool_row(ingest, "toolu_aborted")
    assert row is not None
    assert row.usage_id is None
    assert row.session_id == SESSION
    assert row.duration_ms == 100
    assert _session_tools(ingest) == {"bash": 1}


def test_request_id_redelivery_is_idempotent(ingest):
    """The same tool and api_request delivered twice: one usage, one linked tool."""
    from src.database import get_engine

    batch = [
        _req_tool("tool_decision", "req_dup", "toolu_dup", T0_MS),
        _req_result("req_dup", "toolu_dup", T0_MS + 100),
        _req_api("req_dup", T0_MS + 2000),
    ]
    ingest.post(batch)
    ingest.post(batch)
    ingest.post([batch[2]])
    ingest.post([batch[1]])

    _assert_linked_and_counted(ingest, "toolu_dup")
    with get_engine(ingest.db_path).connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM usage WHERE ts = :ts"),
                {"ts": (T0_MS + 2000) * 1000},
            ).scalar_one()
            == 1
        )
        assert conn.execute(text("SELECT count(*) FROM tool_calls")).scalar_one() == 1


def test_request_id_is_scoped_per_user(ingest):
    """Two users with the same raw request and tool ids never touch each other."""
    from src.auth.tokens import mint_token

    other_session = "ses-161-other"
    token, other = mint_token(
        "tool-link-161-other@example.com", kind="ingest", db_path=ingest.db_path
    )
    other_client = TestClient(ingest.module.app, headers={"x-tokenage-token": token})

    def post_other(records):
        response = other_client.post(
            "/v1/logs", json=_otlp_body(records, session_id=other_session)
        )
        assert response.status_code == 200, response.text
        drain()

    other_ses = {"session.id": other_session}
    ingest.post([_req_tool("tool_decision", "req_same", "toolu_same", T0_MS)])
    post_other(
        [_req_tool("tool_decision", "req_same", "toolu_same", T0_MS, **other_ses)]
    )
    # Only the first user's request arrives: the other user's tool stays unlinked.
    ingest.post([_req_api("req_same", T0_MS + 2000)])
    other_row_id = f"{other.id}:toolu_same"
    rows = _tool_rows(ingest.db_path)
    assert rows[f"{ingest.user_id}:toolu_same"].usage_id == _usage_at(
        ingest, T0_MS + 2000
    )
    assert rows[other_row_id].usage_id is None

    post_other([_req_api("req_same", T0_MS + 3000, input_tokens=1, **other_ses)])
    rows = _tool_rows(ingest.db_path)
    assert rows[other_row_id].usage_id == _usage_at(ingest, T0_MS + 3000)
    assert rows[other_row_id].user_id == other.id
    assert rows[f"{ingest.user_id}:toolu_same"].usage_id == _usage_at(
        ingest, T0_MS + 2000
    )


def test_tool_events_without_request_id_keep_the_prompt_path(ingest):
    """Older clients: request_id only on the api_request, tools linked by prompt."""
    ingest.post(
        [
            _record("tool_decision", T0_MS, tool_name="Bash", tool_use_id="toolu_old"),
            _req_api("req_old_client", T0_MS + 900),
            _record(
                "tool_result",
                T0_MS + 1200,
                tool_name="Bash",
                tool_use_id="toolu_old",
                duration_ms=1200,
            ),
        ]
    )

    _assert_linked_and_counted(ingest, "toolu_old")
    assert _tool_row(ingest, "toolu_old").usage_id == _usage_at(ingest, T0_MS + 900)


@pytest.mark.parametrize("batched", [True, False])
def test_request_id_counts_first_request_tools_of_a_new_session(ingest, batched):
    """Tools written before the session's first api_request are counted once.

    The live shape: parallel Reads and two sub-agent launches, all decided while
    the session's first request still streams, so no session row exists yet.
    """
    req = "req_first"
    decided = [
        ("toolu_r1", "Read"),
        ("toolu_r2", "Read"),
        ("toolu_r3", "Read"),
        ("toolu_a1", "Agent"),
        ("toolu_a2", "Agent"),
    ]
    records = [
        _req_tool("tool_decision", req, tid, T0_MS + i * 10, name)
        for i, (tid, name) in enumerate(decided)
    ]
    records.append(_req_result(req, "toolu_r1", T0_MS + 500, tool_name="Read"))
    records.append(_req_api(req, T0_MS + 2000))
    records += [
        _req_result(req, tid, T0_MS + 3000, tool_name=name) for tid, name in decided[1:]
    ]
    _post(ingest, records, batched)
    # A redelivery and the next request must not count any of them again.
    ingest.post(records)
    ingest.post([_req_api("req_next", T0_MS + 9000)])

    usage_id = _usage_at(ingest, T0_MS + 2000)
    for tid, _ in decided:
        assert _tool_row(ingest, tid).usage_id == usage_id
    assert _session_tools(ingest) == {"read": 3, "agent": 2}


def test_request_id_result_before_decision_links_and_keeps_the_result(ingest):
    """The result can be processed before its decision: one row, dated from it."""
    from src.database import get_engine

    ingest.post(
        [
            _req_result("req_rbd", "toolu_rbd", T0_MS + 500),
            _req_tool("tool_decision", "req_rbd", "toolu_rbd", T0_MS),
            _req_api("req_rbd", T0_MS + 2000),
        ]
    )

    _assert_linked_and_counted(ingest, "toolu_rbd")
    assert _tool_row(ingest, "toolu_rbd").duration_ms == 100
    with get_engine(ingest.db_path).connect() as conn:
        ts = conn.execute(
            text("SELECT ts FROM tool_calls WHERE tool_use_id = :id"),
            {"id": f"{ingest.user_id}:toolu_rbd"},
        ).scalar_one()
    assert ts == T0_MS + 400  # the result's time minus the tool's duration


@pytest.mark.parametrize("proxy_first", [True, False])
def test_request_id_converges_with_the_proxy_report(both_paths, proxy_first):
    """The proxy reports the same request: one usage row, one linked tool row."""
    decision = _req_tool("tool_decision", "req_px", "toolu_1", T0_MS)
    api = _req_api("req_px", T0_MS, input_tokens=800, cache_read_tokens=400)
    if proxy_first:
        both_paths.proxy(cached_tokens=400)
        both_paths.otlp([decision])
    else:
        both_paths.otlp([decision])
        both_paths.proxy(cached_tokens=400)
    both_paths.otlp([api])
    both_paths.otlp([_req_result("req_px", "toolu_1", T0_MS + 1200)])

    (usage_id,) = _usage_ids_at(both_paths.db_path, T0_MS)
    scoped = f"{both_paths.user_id}:toolu_1"
    rows = _tool_rows(both_paths.db_path)
    assert list(rows) == [scoped]
    assert rows[scoped].usage_id == usage_id
    assert rows[scoped].session_id == SESSION
    assert rows[scoped].duration_ms == 100
    assert _session_tools(both_paths) == {"bash": 1}


def test_request_id_caps_the_tools_remembered_per_request(ingest, monkeypatch):
    """Past the cap, or with an over-long id, a tool is recorded but left unlinked."""
    monkeypatch.setattr(ingest.module, "CLAUDE_MAX_REQUEST_TOOLS", 2)
    long_id = "toolu_" + "x" * 300
    ingest.post(
        [
            _req_tool("tool_decision", "req_cap", "toolu_c1", T0_MS),
            _req_tool("tool_decision", "req_cap", long_id, T0_MS + 10),
            _req_tool("tool_decision", "req_cap", "toolu_c2", T0_MS + 20),
            _req_tool("tool_decision", "req_cap", "toolu_c3", T0_MS + 30),
            _req_api("req_cap", T0_MS + 2000),
        ]
    )

    usage_id = _usage_at(ingest, T0_MS + 2000)
    assert _tool_row(ingest, "toolu_c1").usage_id == usage_id
    assert _tool_row(ingest, "toolu_c2").usage_id == usage_id
    assert _tool_row(ingest, "toolu_c3").usage_id is None
    assert _tool_row(ingest, long_id).usage_id is None
    assert _session_tools(ingest) == {"bash": 4}


@pytest.mark.parametrize("batched", [True, False])
def test_request_id_same_shape_usage_never_links_another_requests_tools(
    ingest, batched
):
    """Two requests with identical usage fields share one row (same-shape dedup).

    The row belongs to the request that recorded it first. The other request's
    tools stay unlinked rather than linked to a row that is not theirs, also
    when either api_request is redelivered.
    """
    first = _req_api("req_shape_a", T0_MS + 1000, input_tokens=777)
    second = _req_api("req_shape_b", T0_MS + 1500, input_tokens=777)
    _post(
        ingest,
        [
            _req_tool("tool_decision", "req_shape_a", "toolu_shape_a", T0_MS),
            first,
            _req_result("req_shape_a", "toolu_shape_a", T0_MS + 1100),
            _req_tool("tool_decision", "req_shape_b", "toolu_shape_b", T0_MS + 1200),
            second,
            _req_result("req_shape_b", "toolu_shape_b", T0_MS + 1600),
        ],
        batched,
    )
    ingest.post([second])
    ingest.post([first])
    ingest.post([second])

    (usage_id,) = _usage_ids(ingest)
    assert _tool_row(ingest, "toolu_shape_a").usage_id == usage_id
    assert _tool_row(ingest, "toolu_shape_b").usage_id is None
    assert _session_tools(ingest) == {"bash": 2}
