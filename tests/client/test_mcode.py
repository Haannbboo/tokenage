"""MiniMax Code: plugin install, the ledger hooks and the OTLP spool."""

import io
import json
import os
import shlex
import sqlite3
import time
from pathlib import Path

import pytest

from client import hooks, mcode_hooks, setup
from client.agents import DONE, FAILED, SKIPPED, mcode
from protocol.events import SpoolReport

SECRET = "TOP-SECRET"
SESSION = "mvs_0f1e2d3c"
# The real table, from mcode 0.7.4 (docs/mcode-hooks-ledger.md).
DDL = """
CREATE TABLE local_runtime_token_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  agent_name TEXT NOT NULL,
  framework_type TEXT NOT NULL,
  turn_id TEXT,
  model TEXT,
  ts INTEGER NOT NULL,
  input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL,
  reasoning_tokens INTEGER NOT NULL,
  cache_read_tokens INTEGER NOT NULL,
  cache_write_tokens INTEGER NOT NULL,
  cost_usd REAL,
  raw TEXT
);
CREATE INDEX idx_local_runtime_token_usage_session_ts
  ON local_runtime_token_usage (session_id, ts, id);
"""


@pytest.fixture(autouse=True)
def isolated_client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / ".tokenage"))
    monkeypatch.setenv("TOKENAGE_BIN_DIR", str(tmp_path / "bin dir"))
    for key in ("MINIMAX_DATA_DIR", "MINIMAX_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA"):
        monkeypatch.delenv(key, raising=False)
    sign_in("fake-ingest")


def sign_in(token):
    from client.auth import save_credentials

    save_credentials({"server_url": "https://collector.example", "ingest_token": token})


def ledger(data_dir: Path, ddl: str = DDL) -> Path:
    db = data_dir / "v2" / "sqlite" / "runtime-state.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=wal")
        conn.executescript(ddl)
    return db


def add_row(
    db, turn="turn_1", model="minimax/MiniMax-M3.1-Flash", repeat=1, **counts
) -> int:
    values = {
        "session_id": SESSION,
        "agent_name": "build",
        "framework_type": "native",
        "turn_id": turn,
        "model": model,
        "ts": 1_796_585_618_822,
        "input_tokens": 101,
        "output_tokens": 40,
        "reasoning_tokens": 3,
        "cache_read_tokens": 10,
        "cache_write_tokens": 4,
        "cost_usd": 0.0,
        "raw": f'{{"text": "{SECRET}"}}',
        **counts,
    }
    with sqlite3.connect(db) as conn:  # One transaction, however many rows.
        for _ in range(repeat):
            cursor = conn.execute(
                f"INSERT INTO local_runtime_token_usage ({', '.join(values)}) "
                f"VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()),
            )
        return cursor.lastrowid


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A data dir whose hooks see only the plugin cache path, as mcode does."""
    directory = tmp_path / "profile"
    ledger(directory)
    use(directory, monkeypatch)
    return directory


def use(directory: Path, monkeypatch):
    """What the plugin's hook command sets (mcode strips it from the hook)."""
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(directory))


def run(event, payload, monkeypatch, capsys) -> None:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    assert hooks.main(["mcode", event]) == 0
    assert capsys.readouterr().out == "{}\n"


def hook(event, monkeypatch, capsys, **payload):
    payload = {"session_id": SESSION, "prompt_id": "turn_1", **payload}
    run(event, payload, monkeypatch, capsys)


def spool_files(tmp_path) -> list[Path]:
    directory = tmp_path / ".tokenage" / "spool" / "otlp"
    return sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime_ns)


def spooled(tmp_path) -> list[dict]:
    """Every spooled record as {attribute: value, "_ts": timeUnixNano}."""
    records = []
    for path in spool_files(tmp_path):
        text = path.read_text()
        assert SECRET not in text
        body = json.loads(text)
        (resource,) = body["resourceLogs"]
        assert resource["resource"]["attributes"] == [
            {"key": "service.name", "value": {"stringValue": "mcode"}}
        ]
        for record in resource["scopeLogs"][0]["logRecords"]:
            attributes = {
                a["key"]: next(iter(a["value"].values())) for a in record["attributes"]
            }
            records.append({**attributes, "_ts": record["timeUnixNano"]})
    return records


def completions(tmp_path) -> list[dict]:
    return [
        r for r in spooled(tmp_path) if r["event.name"] == "mcode.message_completed"
    ]


def store_of(record) -> str:
    return record["message.id"].split(":")[0]


def row_of(record) -> int:
    return int(record["message.id"].split(":")[1])


# ----------------------------------------------------------------- hooks


def test_first_run_starts_at_the_newest_row_then_sends_each_request(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    add_row(db)  # Before tokenage: never replayed.
    hook("session-start", monkeypatch, capsys, cwd=str(tmp_path))
    assert spool_files(tmp_path) == []
    first = add_row(db)
    second = add_row(
        db,
        model="custom_provider:OpenRouter/minimax/minimax-m4",  # BYOK, as 0.7.4 writes it
        ts=1_796_585_619_000,
    )
    hook("stop", monkeypatch, capsys)

    one, two = completions(tmp_path)
    assert store_of(one) == store_of(two) and len(store_of(one)) == 16
    assert one["message.id"] == f"{store_of(one)}:{first}:1796585618822"
    assert two["message.id"] == f"{store_of(one)}:{second}:1796585619000"
    assert one == {
        "event.name": "mcode.message_completed",
        "session.id": SESSION,
        "message.id": one["message.id"],
        "model": "MiniMax-M3.1-Flash",
        "provider": "minimax",
        "tokenage.base_url_host": "agent.minimax.io",  # The managed default.
        "input_tokens": "101",
        "output_tokens": "40",
        "reasoning_token_count": "3",
        "cache_read_tokens": "10",
        "cache_creation_tokens": "4",
        "http.response.status_code": "200",
        "_ts": str(1_796_585_618_822 * 1_000_000),
    }
    assert (two["model"], two["provider"]) == ("minimax/minimax-m4", "openrouter")

    hook("stop", monkeypatch, capsys)  # Nothing new: nothing resent.
    assert len(completions(tmp_path)) == 2


def test_byok_provider_id_is_reported_only_when_public(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db, model="minimax/MiniMax-M4")
    add_row(db, model="custom_provider:openrouter/minimax/minimax-m4")
    add_row(db, model="custom_provider:acme-gw/gpt-5")  # User-chosen: private.
    hook("stop", monkeypatch, capsys)

    providers = [record["provider"] for record in completions(tmp_path)]
    assert providers == ["minimax", "openrouter", "custom"]


def test_session_start_spools_the_project(tmp_path, data_dir, monkeypatch, capsys):
    project = tmp_path / "my-project"
    project.mkdir()
    hook("session-start", monkeypatch, capsys, cwd=str(project))
    (path,) = (tmp_path / ".tokenage" / "spool").glob("*.json")
    report = SpoolReport.model_validate_json(path.read_text())
    assert (report.agent, report.session_id, report.project) == (
        "mcode",
        SESSION,
        "my-project",
    )


def test_tool_calls_attach_to_the_request_that_made_them(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    asked = add_row(db)
    tool = {"tool_name": "read", "tool_use_id": "toolu_1", "tool_input": {"p": SECRET}}
    hook("pre-tool-use", monkeypatch, capsys, **tool)
    clock["ms"] += 50
    hook("post-tool-use", monkeypatch, capsys, duration_ms=42, **tool)
    # PostToolUse without its PreToolUse still records the call.
    hook("post-tool-use", monkeypatch, capsys, tool_name="bash", tool_use_id="t2")
    add_row(db)
    hook("stop", monkeypatch, capsys)

    records = spooled(tmp_path)
    assert [r["event.name"].split(".")[1] for r in records] == [
        "tool_decision",
        "tool_decision",
        "message_completed",
        "message_completed",
    ]
    read, bash, completion = records[:3]
    assert read["message.id"] == bash["message.id"] == completion["message.id"]
    assert row_of(completion) == asked
    assert (read["tool_name"], read["duration_ms"]) == ("read", "42")
    assert read["_ts"] == str((clock["ms"] - 50) * 1_000_000)
    assert len(read["call_id"]) == 32 and "toolu_1" not in read["call_id"]
    assert bash["tool_name"] == "bash" and "duration_ms" not in bash
    state = json.loads(next(mcode_hooks.state_dir().glob("*.json")).read_text())
    assert state["tools"] == []


@pytest.fixture
def clock(monkeypatch):
    now = {"ms": 1_800_000_000_000}
    monkeypatch.setattr(mcode_hooks.time, "time_ns", lambda: now["ms"] * 1_000_000)
    return now


def test_a_failed_turn_is_recovered_by_the_next_hook(
    tmp_path, data_dir, monkeypatch, capsys
):
    """mcode skips Stop on errors and SIGINT, but has committed the rows."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db)
    tool = {"tool_name": "read", "tool_use_id": "toolu_1"}
    hook("pre-tool-use", monkeypatch, capsys, **tool)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=7, **tool)
    add_row(db, output_tokens=2)  # The partial, cancelled request.
    # No Stop. The next session, any session, sends them.
    hook("session-start", monkeypatch, capsys, session_id="mvs_next")
    records = spooled(tmp_path)
    assert [r["event.name"] for r in records] == [
        "mcode.tool_decision",
        "mcode.message_completed",
        "mcode.message_completed",
    ]
    assert records[0]["duration_ms"] == "7"
    hook("stop", monkeypatch, capsys)
    assert len(spooled(tmp_path)) == 3


def test_rows_with_no_model_are_skipped_not_guessed(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db, model=None)
    add_row(db, session_id="bad session")
    kept = add_row(db, model="MiniMax-M3")  # No provider prefix.
    hook("stop", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == kept
    assert only["model"] == "MiniMax-M3" and "provider" not in only
    state = json.loads(next(mcode_hooks.state_dir().glob("*.json")).read_text())
    assert state["cursor"] == kept


def test_two_data_dirs_keep_their_own_cursor_and_ids(tmp_path, monkeypatch, capsys):
    first, second = tmp_path / "one", tmp_path / "two"
    for directory in (first, second):
        ledger(directory)
        use(directory, monkeypatch)
        hook("session-start", monkeypatch, capsys)
    add_row(first / mcode_hooks.LEDGER)
    add_row(second / mcode_hooks.LEDGER)
    use(first, monkeypatch)
    hook("stop", monkeypatch, capsys)
    use(second, monkeypatch)
    hook("stop", monkeypatch, capsys)

    one, two = completions(tmp_path)
    assert row_of(one) == row_of(two) == 1
    assert store_of(one) != store_of(two)
    assert len(list(mcode_hooks.state_dir().glob("*.json"))) == 2


def test_data_dir_falls_back_to_the_default_profile(tmp_path, monkeypatch):
    assert mcode_hooks.data_dir() == tmp_path / ".minimax"
    monkeypatch.setenv("MINIMAX_DATA_DIR", "relative")
    assert mcode_hooks.data_dir() == tmp_path / ".minimax"
    # Not created yet is fine: the plugin's own data dir is never guessed.
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(tmp_path / "custom"))
    assert mcode_hooks.data_dir() == tmp_path / "custom"


def test_a_new_login_starts_at_the_newest_row(tmp_path, data_dir, monkeypatch, capsys):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db)
    sign_in("another-token")  # The first login's row is never sent as this one.
    hook("pre-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t")
    hook("stop", monkeypatch, capsys)
    assert spool_files(tmp_path) == []
    kept = add_row(db, turn="turn_2")
    hook("stop", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == kept


def test_signed_out_rows_are_passed_unsent(tmp_path, data_dir, monkeypatch, capsys):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    (tmp_path / ".tokenage" / "credentials.json").unlink()
    add_row(db)
    hook("stop", monkeypatch, capsys)
    sign_in("fake-ingest")
    hook("session-start", monkeypatch, capsys)
    kept = add_row(db)
    hook("stop", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == kept


def test_a_failed_spool_keeps_the_rows_for_the_next_hook(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db)
    with monkeypatch.context() as patch:
        patch.setattr(mcode_hooks, "_spool", lambda *a, **k: False)
        hook("stop", monkeypatch, capsys)
    assert spool_files(tmp_path) == []
    hook("stop", monkeypatch, capsys)
    assert len(completions(tmp_path)) == 1


def test_a_long_backlog_is_split_into_bounded_files(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db, repeat=250)
    hook("stop", monkeypatch, capsys)
    files = spool_files(tmp_path)
    assert len(completions(tmp_path)) == 250
    assert len({r["message.id"] for r in completions(tmp_path)}) == 250
    for path in files:
        records = json.loads(path.read_text())["resourceLogs"][0]["scopeLogs"][0]
        assert len(records["logRecords"]) <= mcode_hooks.OTLP_MAX_RECORDS
        assert path.stat().st_size <= mcode_hooks.OTLP_MAX_BYTES


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE something_else (id INTEGER PRIMARY KEY)",
        DDL.replace("cache_write_tokens INTEGER NOT NULL,", ""),
        DDL.replace("id INTEGER PRIMARY KEY AUTOINCREMENT", "id INTEGER"),
    ],
)
def test_an_unknown_ledger_fails_open(tmp_path, monkeypatch, capsys, ddl):
    directory = tmp_path / "future"
    db = ledger(directory, ddl)
    use(directory, monkeypatch)
    for event in mcode_hooks.EVENTS:
        hook(event, monkeypatch, capsys, tool_name="read", tool_use_id="t")
    assert spool_files(tmp_path) == []
    # At most the not-created-yet marker (cursor 0), never a drained cursor.
    for path in mcode_hooks.state_dir().glob("*.json"):
        assert json.loads(path.read_text())["cursor"] == 0
    assert mcode_hooks.ledger_supported(directory) is False
    assert mcode_hooks.ledger_supported(tmp_path / "missing") is None
    with sqlite3.connect(db) as conn:  # Untouched: still opens, no new tables.
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("payload", ["", "not json", "[]", '{"session_id": 1}'])
@pytest.mark.parametrize("event", [*mcode_hooks.EVENTS, "unknown"])
def test_hooks_always_answer_and_never_fail(
    tmp_path, data_dir, monkeypatch, capsys, event, payload
):
    run(event, payload, monkeypatch, capsys)


def test_the_ledger_is_opened_read_only(tmp_path, data_dir):
    db = data_dir / mcode_hooks.LEDGER
    with pytest.raises(sqlite3.OperationalError):
        with mcode_hooks.connect(db) as conn:
            conn.execute("DELETE FROM local_runtime_token_usage")


# ----------------------------------------------------------------- setup


def target(tmp_path) -> Path:
    return tmp_path / ".minimax" / "plugins" / "tokenage"


def test_configure_installs_a_hooks_only_plugin(tmp_path):
    assert mcode.configure(target(tmp_path), "https://unused") == DONE
    manifest = target(tmp_path) / ".claude-plugin" / "plugin.json"
    document = json.loads(manifest.read_text())
    assert document["name"] == "tokenage" and document["author"] == {"name": "tokenage"}
    command = document["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert shlex.split(command) == [
        "env",
        f"TOKENAGE_HOME={tmp_path / '.tokenage'}",
        f"MINIMAX_DATA_DIR={tmp_path / '.minimax'}",
        str(tmp_path / "bin dir" / "tokenage"),
        *["hook", "mcode", "stop"],
    ]
    assert document["hooks"]["PreToolUse"][0]["matcher"] == "*"
    assert "unused" not in manifest.read_text()
    assert mcode.state(target(tmp_path)) is True
    assert setup.agent_targets()["mcode"] == str(target(tmp_path))


def test_state_needs_every_hook(tmp_path):
    mcode.configure(target(tmp_path), "")
    manifest = target(tmp_path) / ".claude-plugin" / "plugin.json"
    document = json.loads(manifest.read_text())
    del document["hooks"]["PostToolUse"]
    manifest.write_text(json.dumps(document))
    assert mcode.state(target(tmp_path)) is False


def test_another_plugin_named_tokenage_is_left_alone(tmp_path):
    manifest = target(tmp_path) / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name": "tokenage", "author": {"name": "someone"}}')
    assert mcode.configure(target(tmp_path), "") == FAILED
    assert mcode.disable(target(tmp_path), None) == SKIPPED
    assert mcode.state(target(tmp_path)) is False
    assert "someone" in manifest.read_text()


def test_disable_removes_the_plugin_and_cursors(tmp_path, monkeypatch, capsys):
    data = tmp_path / ".minimax"
    ledger(data)
    mcode.configure(target(tmp_path), "")
    capsys.readouterr()
    use(data, monkeypatch)
    hook("session-start", monkeypatch, capsys)
    assert any(mcode_hooks.state_dir().iterdir())
    assert mcode.disable(target(tmp_path), None) == DONE
    assert not target(tmp_path).exists()
    assert not mcode_hooks.state_dir().exists()
    assert (data / "plugins").is_dir()  # mcode's own directory stays.
    assert mcode.disable(target(tmp_path), None) == SKIPPED


def test_mcode_is_detected_off_path_and_health_reports_support(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup.agent_path("mcode") is None
    executable = tmp_path / ".minimax-code" / "bin" / "mcode"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    assert setup.agent_path("mcode") == str(executable)
    assert "mcode" in setup.installed_agents()

    endpoint = "https://collector.example/otlp/v1/logs"
    assert setup.read_agent_states(endpoint)["mcode"]["status"] == "missing_config"
    mcode.configure(target(tmp_path), endpoint)
    assert setup.read_agent_states(endpoint)["mcode"]["status"] == "ready"
    ledger(tmp_path / ".minimax", "CREATE TABLE renamed (id INTEGER PRIMARY KEY)")
    health = setup.read_agent_states(endpoint)["mcode"]
    assert (health["status"], health["endpoint_matches"]) == ("unsupported", False)


def test_mcode_data_dir_follows_minimax_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(tmp_path / "profile"))
    assert setup.agent_targets()["mcode"] == str(
        tmp_path / "profile" / "plugins" / "tokenage"
    )


def test_disable_agents_sweeps_the_plugin_without_the_command(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    mcode.configure(target(tmp_path), "")
    outcome = setup.disable_agents(expected_endpoint=None)
    assert "mcode" in outcome.removed
    assert not target(tmp_path).exists()


def test_stop_untracked_agents_removes_an_unchosen_plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    mcode.configure(target(tmp_path), "")
    setup.stop_untracked_agents([], "https://collector.example/otlp/v1/logs")
    assert not target(tmp_path).exists()


# ------------------------------------------------------------ review fixes


def test_a_ledger_reset_in_place_is_sent_from_its_first_row(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    add_row(db, repeat=5)
    hook("session-start", monkeypatch, capsys)  # Cursor at row 5.
    with sqlite3.connect(db) as conn:  # Same file and inode, ids restart.
        conn.executescript("DROP TABLE local_runtime_token_usage;" + DDL)
        conn.execute("DELETE FROM sqlite_sequence")
    first = add_row(db, ts=1_796_585_700_000)
    hook("stop", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == first == 1
    # Not the id an old row 1 had: the server would dedup it away.
    assert only["message.id"].endswith(":1:1796585700000")


def test_a_reset_ledger_that_grew_past_the_cursor_is_detected(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    add_row(db, repeat=2)
    hook("session-start", monkeypatch, capsys)  # Cursor at row 2.
    db.unlink()
    ledger(data_dir)
    add_row(db, repeat=3, ts=1_796_585_700_000)  # Row 2 is another request now.
    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [1, 2, 3]


def test_a_replaced_file_with_the_same_rows_keeps_its_cursor(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    add_row(db)
    hook("session-start", monkeypatch, capsys)
    kept = add_row(db, turn="turn_2")  # Written before a cancelled turn's Stop.
    copy = db.with_name("swap.sqlite")
    with sqlite3.connect(db) as conn:
        conn.execute("VACUUM INTO ?", (str(copy),))
    copy.replace(db)  # A new inode, the same ledger.
    db.with_name(db.name + "-wal").unlink(missing_ok=True)
    db.with_name(db.name + "-shm").unlink(missing_ok=True)
    hook("session-start", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == kept


def test_a_fresh_profiles_first_turn_is_sent(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "new"
    use(directory, monkeypatch)
    hook("session-start", monkeypatch, capsys)  # mcode has not made the ledger.
    first = add_row(ledger(directory), ts=time.time_ns() // 1_000_000)
    hook("stop", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == first


def test_a_ledger_that_appears_with_history_is_not_backfilled(
    tmp_path, monkeypatch, capsys
):
    directory = tmp_path / "new"
    use(directory, monkeypatch)
    hook("session-start", monkeypatch, capsys)  # No ledger yet.
    db = ledger(directory)
    add_row(db, repeat=50)  # Old rows, e.g. migrated in.
    first = add_row(db, ts=time.time_ns() // 1_000_000)
    hook("stop", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == first


def test_a_new_store_prunes_retired_states(tmp_path, data_dir, monkeypatch, capsys):
    states = mcode_hooks.state_dir()
    states.mkdir(parents=True)
    old = states / "retired.json"
    old.write_text("{}")
    os.utime(old, (0, 0))
    hook("session-start", monkeypatch, capsys)
    assert not old.exists() and any(states.glob("*.json"))


def test_health_waits_for_an_unmigrated_or_busy_ledger(tmp_path, monkeypatch):
    directory = tmp_path / "profile"
    db = directory / mcode_hooks.LEDGER
    db.parent.mkdir(parents=True)
    db.write_bytes(b"")  # Created, not migrated yet.
    assert mcode_hooks.ledger_supported(directory) is None

    def busy(_db):
        raise sqlite3.OperationalError("database is locked")

    ledger(directory)
    monkeypatch.setattr(mcode_hooks, "connect", busy)
    assert mcode_hooks.ledger_supported(directory) is None


def test_state_checks_the_baked_tokenage_home(tmp_path, monkeypatch):
    mcode.configure(target(tmp_path), "")
    assert mcode.state(target(tmp_path)) is True
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / "moved"))
    assert mcode.state(target(tmp_path)) is False


def test_mcode_plugin_disable_is_its_own_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    db = ledger(tmp_path / ".minimax")
    mcode.configure(target(tmp_path), "")
    with sqlite3.connect(db) as conn:  # What `mcode plugin disable` records.
        conn.execute(
            "CREATE TABLE local_runtime_plugin_local_disabled "
            "(canonical_root TEXT PRIMARY KEY, updated_at_ms INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO local_runtime_plugin_local_disabled VALUES (?, 0)",
            (str(target(tmp_path)),),
        )
    health = setup.read_agent_states("https://c")["mcode"]
    assert (health["status"], health["endpoint_matches"]) == ("plugin_disabled", False)
    capsys.readouterr()
    assert mcode.configure(target(tmp_path), "") == DONE
    assert "run `mcode plugin enable tokenage`" in capsys.readouterr().out


def test_a_new_data_dir_removes_the_old_profiles_plugin(tmp_path, monkeypatch):
    first = tmp_path / "a" / "plugins" / "tokenage"
    second = tmp_path / "b" / "plugins" / "tokenage"
    mcode.configure(first, "")
    mcode.configure(second, "")
    assert not first.exists()
    assert setup.disable_agents(expected_endpoint=None).removed == ["mcode"]
    assert not second.exists()


def test_a_relative_data_dir_is_ignored_like_the_hook_does(tmp_path, monkeypatch):
    monkeypatch.setenv("MINIMAX_DATA_DIR", "profile")
    assert mcode.default_data_dir() == tmp_path / ".minimax"


def test_the_configured_data_dir_is_used_without_the_variable(tmp_path, monkeypatch):
    profile = tmp_path / "work"
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(profile))
    assert setup.wire_agents(logs_endpoint="https://c", token=None, agents=["mcode"])
    monkeypatch.delenv("MINIMAX_DATA_DIR")  # The service, or another shell.
    plugin = profile / "plugins" / "tokenage"
    assert setup.agent_targets()["mcode"] == str(plugin)
    assert setup.read_agent_states(None)["mcode"]["configured"] is True
    assert "mcode" in setup.disable_agents(expected_endpoint=None).removed
    assert not plugin.exists()


def test_disable_keeps_a_lock_a_running_hook_holds(tmp_path, data_dir, monkeypatch):
    import fcntl
    import os

    mcode.configure(data_dir / "plugins" / "tokenage", "")
    states = mcode_hooks.state_dir()
    states.mkdir(parents=True)
    (states / "a.json").write_text("{}")
    lock = states / "a.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert mcode.disable(data_dir / "plugins" / "tokenage", None) == DONE
        assert lock.exists() and not (states / "a.json").exists()
    finally:
        os.close(fd)


# ------------------------------------------------------------ CodeRabbit round


def test_disable_also_removes_the_saved_profiles_plugin(tmp_path, monkeypatch):
    saved = tmp_path / "a" / "plugins" / "tokenage"
    mcode.configure(saved, "")
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(tmp_path / "b"))  # Points elsewhere.
    assert setup.disable_agents(expected_endpoint=None).removed == ["mcode"]
    assert not saved.exists()
    mcode.configure(saved, "")
    setup.stop_untracked_agents([], "https://collector.example/otlp/v1/logs")
    assert not saved.exists()


def test_a_failed_old_plugin_removal_keeps_the_saved_profile(tmp_path, monkeypatch):
    first = tmp_path / "a" / "plugins" / "tokenage"
    second = tmp_path / "b" / "plugins" / "tokenage"
    mcode.configure(first, "")
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == first / mcode.MANIFEST:
            raise PermissionError(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert mcode.configure(second, "") == FAILED
    assert not (second / mcode.MANIFEST).exists()
    assert mcode.default_data_dir() == tmp_path / "a"


def test_a_cleanup_failure_after_the_manifest_is_gone_installs_the_new_profile(
    tmp_path, monkeypatch
):
    first = tmp_path / "a" / "plugins" / "tokenage"
    second = tmp_path / "b" / "plugins" / "tokenage"
    mcode.configure(first, "")
    states = mcode_hooks.state_dir()
    states.mkdir(parents=True)
    (states / "cursor.json").write_text("{}")
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.parent == states:  # The cursor sweep: the manifest is gone by now.
            raise PermissionError(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    # Nothing is left of the old profile, so tracking moves instead of stopping.
    assert mcode.configure(second, "") == DONE
    assert not (first / mcode.MANIFEST).exists()
    assert (second / mcode.MANIFEST).exists()
    assert mcode.default_data_dir() == tmp_path / "b"


def test_the_cursor_mark_reads_the_ledger_the_drain_read(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    add_row(db, repeat=2)
    hook("session-start", monkeypatch, capsys)  # Cursor at row 2.
    add_row(db, repeat=3)
    drain = mcode_hooks._drain

    def drain_then_reset(*args):
        drain(*args)  # Cursor at row 5; then the ledger restarts in place.
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM local_runtime_token_usage")
            conn.execute("DELETE FROM sqlite_sequence")
        add_row(db, repeat=5, ts=1_796_585_700_000)

    monkeypatch.setattr(mcode_hooks, "_drain", drain_then_reset)
    hook("stop", monkeypatch, capsys)
    monkeypatch.setattr(mcode_hooks, "_drain", drain)
    hook("stop", monkeypatch, capsys)
    new = [r for r in completions(tmp_path) if r["_ts"].startswith("1796585700000")]
    assert sorted(row_of(r) for r in new) == [1, 2, 3, 4, 5]


# ------------------------------------------------------ CodeRabbit round 2


def test_a_symlinked_profile_is_not_a_switch(tmp_path):
    """MINIMAX_DATA_DIR moved from a profile to a symlink to it selects the same
    database: the plugin is one, and its cursor must not be swept."""
    real, alias = tmp_path / "real", tmp_path / "alias"
    (real / "plugins").mkdir(parents=True)
    alias.symlink_to(real)
    mcode.configure(real / "plugins" / "tokenage", "")
    states = mcode_hooks.state_dir()
    states.mkdir(parents=True, exist_ok=True)
    (states / "cursor.json").write_text('{"cursor": 7}')

    assert mcode.configure(alias / "plugins" / "tokenage", "") == DONE
    assert (states / "cursor.json").exists()  # Pending rows are still tracked.
    assert mcode.state(alias / "plugins" / "tokenage") is True
    # The manifest is still rewritten for the environment path that changed.
    command = json.loads((alias / "plugins" / "tokenage" / mcode.MANIFEST).read_text())[
        "hooks"
    ]["Stop"][0]["hooks"][0]["command"]
    assert f"MINIMAX_DATA_DIR={alias}" in shlex.split(command)


def test_the_cursor_needs_an_integer_rowid_alias(tmp_path):
    """A TEXT primary key is not a rowid alias, so the cursor cannot order it."""
    text = tmp_path / "text"
    ledger(
        text, DDL.replace("id INTEGER PRIMARY KEY AUTOINCREMENT", "id TEXT PRIMARY KEY")
    )
    assert mcode_hooks.ledger_supported(text) is False
    # The same rowid alias, declared in any case.
    lower = tmp_path / "lower"
    ledger(
        lower,
        DDL.replace(
            "id INTEGER PRIMARY KEY AUTOINCREMENT",
            "id integer primary key autoincrement",
        ),
    )
    assert mcode_hooks.ledger_supported(lower) is True


def test_another_logins_waiting_checkpoint_is_replaced(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "new"
    use(directory, monkeypatch)
    hook("session-start", monkeypatch, capsys)  # No ledger yet: account A waits.
    sign_in("another-token")
    hook("session-start", monkeypatch, capsys)  # Account B: its own first turn.
    first = add_row(ledger(directory), ts=time.time_ns() // 1_000_000)
    hook("stop", monkeypatch, capsys)
    (only,) = completions(tmp_path)
    assert row_of(only) == first


def test_the_same_logins_waiting_checkpoint_is_kept(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "new"
    use(directory, monkeypatch)
    hook("session-start", monkeypatch, capsys)
    (path,) = mcode_hooks.state_dir().glob("*.json")
    before = path.read_text()
    hook("session-start", monkeypatch, capsys)
    assert path.read_text() == before


# ------------------------------------------------------ CodeRabbit round 3


def test_a_timeout_after_a_spooled_batch_saves_its_cursor(
    tmp_path, data_dir, monkeypatch, capsys
):
    """The hook's time budget can run out in the middle of a drain. What was
    already spooled is saved then, or a slow system re-spools the same prefix
    forever and never reaches the later rows."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)  # Cursor at 0.
    add_row(db, repeat=250)
    hook("pre-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t")
    records = mcode_hooks._row_records
    converted = []

    def converting(row, *args):
        converted.append(row[0])
        if len(converted) > mcode_hooks.DRAIN_ROWS:  # The budget ends in page 2.
            raise TimeoutError()  # What SIGALRM raises in main().

        return records(row, *args)

    monkeypatch.setattr(mcode_hooks, "_row_records", converting)
    hook("stop", monkeypatch, capsys)
    monkeypatch.setattr(mcode_hooks, "_row_records", records)

    assert sorted(row_of(r) for r in completions(tmp_path)) == list(range(1, 101))
    state = json.loads(next(mcode_hooks.state_dir().glob("*.json")).read_text())
    assert state["cursor"] == 100
    assert state["mark"] == [SESSION, 1_796_585_618_822]
    assert [tool["row_id"] for tool in state["tools"]] == [250]

    hook("stop", monkeypatch, capsys)  # Page 1 is not spooled a second time.
    assert sorted(row_of(r) for r in completions(tmp_path)) == list(range(1, 251))
    state = json.loads(next(mcode_hooks.state_dir().glob("*.json")).read_text())
    assert state["tools"] == []


def test_a_composite_primary_key_is_not_a_rowid_alias(tmp_path, monkeypatch, capsys):
    """With PRIMARY KEY (id, session_id) an id can recur in another session, so
    a row that lands below the cursor is never read and its usage is lost."""
    directory = tmp_path / "composite"
    ledger(
        directory,
        DDL.replace(
            "id INTEGER PRIMARY KEY AUTOINCREMENT", "id INTEGER NOT NULL"
        ).replace(
            "  raw TEXT\n);",
            "  raw TEXT,\n  PRIMARY KEY (id, session_id)\n);",
        ),
    )
    use(directory, monkeypatch)
    for event in mcode_hooks.EVENTS:
        hook(event, monkeypatch, capsys, tool_name="read", tool_use_id="t")
    assert spool_files(tmp_path) == []
    assert mcode_hooks.ledger_supported(directory) is False


def test_disable_finishes_a_cursor_cleanup_the_manifest_left_behind(
    tmp_path, monkeypatch
):
    """A cleanup that failed after the manifest was unlinked leaves cursors a
    later disable must still sweep: a re-enable would reuse them and send the
    usage recorded while tracking was off."""
    mcode.configure(target(tmp_path), "")
    states = mcode_hooks.state_dir()
    states.mkdir(parents=True)
    (states / "cursor.json").write_text("{}")
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.parent == states:  # The cursor sweep: the manifest is gone by now.
            raise PermissionError(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert mcode.disable(target(tmp_path), None) == FAILED
    assert not (target(tmp_path) / mcode.MANIFEST).exists()
    monkeypatch.setattr(Path, "unlink", real_unlink)

    assert mcode.disable(target(tmp_path), None) == SKIPPED
    assert not mcode_hooks.state_dir().exists()


# ---------------------------------------------------- mid-turn reporting


def state() -> dict:
    return json.loads(next(mcode_hooks.state_dir().glob("*.json")).read_text())


def tick(clock, ms: int = mcode_hooks.DRAIN_INTERVAL_MS) -> None:
    """Let the PostToolUse throttle pass."""
    clock["ms"] += ms


def decisions(tmp_path) -> list[dict]:
    return [r for r in spooled(tmp_path) if r["event.name"].endswith("tool_decision")]


def test_post_tool_use_reports_the_rows_a_running_turn_has_finished(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """A long turn no longer waits for Stop: each tool call sends the rows
    before it, and keeps only the row that may still get tools."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    first = add_row(db)
    tool = {"tool_name": "read", "tool_use_id": "toolu_1"}
    hook("pre-tool-use", monkeypatch, capsys, **tool)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=42, **tool)
    # The newest row of its turn can still receive a call: nothing is sent.
    assert spool_files(tmp_path) == []

    second = add_row(db)
    tick(clock)
    hook("post-tool-use", monkeypatch, capsys, tool_name="bash", tool_use_id="t2")
    assert [row_of(r) for r in completions(tmp_path)] == [first]
    assert state()["cursor"] == first

    hook("stop", monkeypatch, capsys)  # Stop still sends everything.
    assert [row_of(r) for r in completions(tmp_path)] == [first, second]
    (read,) = [r for r in decisions(tmp_path) if r["tool_name"] == "read"]
    assert row_of(read) == first and read["duration_ms"] == "42"
    (bash,) = [r for r in decisions(tmp_path) if r["tool_name"] == "bash"]
    assert row_of(bash) == second
    assert state()["tools"] == []


def test_parallel_tool_calls_are_not_lost_to_a_mid_turn_drain(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """One response asks for two tools. The first PostToolUse must not spool
    its row: the second call would find it already sent and be dropped."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    asked = add_row(db)
    one = {"tool_name": "read", "tool_use_id": "toolu_a"}
    two = {"tool_name": "bash", "tool_use_id": "toolu_b"}
    hook("pre-tool-use", monkeypatch, capsys, **one)
    hook("pre-tool-use", monkeypatch, capsys, **two)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=10, **one)
    assert spool_files(tmp_path) == []
    tick(clock)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=20, **two)
    assert spool_files(tmp_path) == []

    add_row(db)
    hook("stop", monkeypatch, capsys)
    assert [r["tool_name"] for r in decisions(tmp_path)] == ["read", "bash"]
    assert {row_of(r) for r in decisions(tmp_path)} == {asked}
    assert [r["duration_ms"] for r in decisions(tmp_path)] == ["10", "20"]


def test_a_late_hook_of_an_earlier_turn_still_attaches(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """mcode skips Stop on a cancelled turn, and the last hook of that turn
    can arrive after the next turn has started. Its row is still the newest of
    its own turn, so it stays held and the late call attaches to it."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    cancelled = add_row(db, turn="turn_1")  # The user pressed Esc: no Stop.
    second = add_row(db, turn="turn_2")
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        prompt_id="turn_2",
        tool_name="read",
        tool_use_id="t1",
    )
    assert spool_files(tmp_path) == []

    tick(clock)
    hook(  # The cancelled turn's hook, delivered late.
        "post-tool-use",
        monkeypatch,
        capsys,
        prompt_id="turn_1",
        tool_name="bash",
        tool_use_id="t2",
    )
    assert spool_files(tmp_path) == []

    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [cancelled, second]
    assert [(r["tool_name"], row_of(r)) for r in decisions(tmp_path)] == [
        ("bash", cancelled),
        ("read", second),
    ]


def test_a_denied_call_never_blocks_stop(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """A call mcode never finishes — denied, with no PostToolUse at all — holds
    its row back from the mid-turn drain, and stops nothing: Stop sends
    everything."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    asked = add_row(db)
    hook("pre-tool-use", monkeypatch, capsys, tool_name="bash", tool_use_id="denied")
    newest = add_row(db)
    # No duration_ms: the call is over all the same.
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t2")
    # Neither call has reported a duration: both rows wait for Stop.
    assert spool_files(tmp_path) == []

    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [asked, newest]
    assert [(r["tool_name"], r.get("duration_ms")) for r in decisions(tmp_path)] == [
        ("bash", None),
        ("read", None),
    ]


def test_a_post_tool_use_without_a_tool_name_finishes_its_call(
    tmp_path, data_dir, monkeypatch, capsys
):
    """The staged entry is found by call id before tool_name is validated."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    asked = add_row(db)
    hook("pre-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="toolu_1")
    add_row(db)
    hook("post-tool-use", monkeypatch, capsys, tool_use_id="toolu_1", duration_ms=7)

    assert [row_of(r) for r in completions(tmp_path)] == [asked]
    (read,) = decisions(tmp_path)
    assert (read["tool_name"], read["duration_ms"]) == ("read", "7")


def test_a_row_without_a_turn_is_never_held(tmp_path, data_dir, monkeypatch, capsys):
    """_tool can never bind a call to a row with no turn, so holding one would
    only stall the rows after it."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    unturned = add_row(db, turn=None)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    assert [row_of(r) for r in completions(tmp_path)] == [unturned]


def test_another_sessions_newest_row_is_not_spooled_by_this_sessions_hook(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """Two sessions share one cursor: the row a concurrent session may still
    attach tools to is held by either session's PostToolUse."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    other = add_row(db, session_id="mvs_other")
    mine = add_row(db)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    assert spool_files(tmp_path) == []

    tick(clock)
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        session_id="mvs_other",
        tool_name="bash",
        tool_use_id="t2",
    )
    assert spool_files(tmp_path) == []

    hook("stop", monkeypatch, capsys)  # Stop holds nothing back.
    assert [row_of(r) for r in completions(tmp_path)] == [other, mine]
    assert [r["tool_name"] for r in decisions(tmp_path)] == ["bash", "read"]


def test_stops_in_any_session_order_leave_nothing_behind(
    tmp_path, data_dir, monkeypatch, capsys
):
    """Stop and SessionStart drain every session: two sessions that stop in the
    opposite order of their rows must not strand either one's usage."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    first = add_row(db, session_id="mvs_a")
    second = add_row(db, session_id="mvs_b")
    hook("stop", monkeypatch, capsys, session_id="mvs_b")
    hook("stop", monkeypatch, capsys, session_id="mvs_a")
    assert [row_of(r) for r in completions(tmp_path)] == [first, second]
    assert state()["cursor"] == second

    third = add_row(db, session_id="mvs_a")
    hook("session-start", monkeypatch, capsys, session_id="mvs_c")
    assert [row_of(r) for r in completions(tmp_path)] == [first, second, third]


def test_post_tool_use_drains_at_most_once_every_interval(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """Offline work must not write one spool file per tool call."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    first = add_row(db)
    # Every call reports a duration: none of them holds its row back.
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=1,
        tool_name="read",
        tool_use_id="t1",
    )
    add_row(db)
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=1,
        tool_name="read",
        tool_use_id="t2",
    )
    assert spool_files(tmp_path) == []  # Throttled; the call is still staged.
    assert len(state()["tools"]) == 2

    tick(clock)
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=1,
        tool_name="read",
        tool_use_id="t3",
    )
    assert [row_of(r) for r in completions(tmp_path)] == [first]
    assert state()["drained_ms"] == clock["ms"]
    assert len(spool_files(tmp_path)) == 1


def test_the_throttle_clock_is_read_under_the_store_lock(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """Two hooks that start together must not both drain: the second compares
    against the time it got the lock, not the time it started."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    stamped = state()["drained_ms"]
    assert stamped == clock["ms"]

    real = mcode_hooks._lock

    def locking(path):
        fd = real(path)
        tick(clock)  # The hook waited for the lock while the interval passed.
        return fd

    monkeypatch.setattr(mcode_hooks, "_lock", locking)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t2")
    monkeypatch.setattr(mcode_hooks, "_lock", real)
    assert state()["drained_ms"] == stamped + mcode_hooks.DRAIN_INTERVAL_MS


def test_the_throttle_restarts_after_a_backward_clock_step(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    assert state()["drained_ms"] == clock["ms"]

    clock["ms"] -= 2 * mcode_hooks.DRAIN_INTERVAL_MS
    stamped = clock["ms"]
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t2")
    assert state()["drained_ms"] == stamped

    tick(clock, 1)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t3")
    assert state()["drained_ms"] == stamped


def test_a_drain_that_can_spool_nothing_reads_no_endpoints(
    tmp_path, data_dir, monkeypatch, capsys
):
    """The common PostToolUse holds everything back; it must not pay for the
    config, region and client.yaml reads while it holds the store lock."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    add_row(db)
    calls = []
    real = mcode_hooks._endpoints
    monkeypatch.setattr(
        mcode_hooks,
        "_endpoints",
        lambda *args: (calls.append(args), real(*args))[1],
    )
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    assert calls == []
    assert spool_files(tmp_path) == []
    assert len(state()["tools"]) == 1  # The hook ran; only the drain was skipped.


def test_the_hold_query_reads_only_the_rows_past_the_cursor(tmp_path, data_dir):
    """The hold is computed once per hook, from a primary-key range scan: a
    whole-ledger scan would grow with the ledger's lifetime."""
    db = data_dir / mcode_hooks.LEDGER
    add_row(db, repeat=20_000)
    with sqlite3.connect(db) as conn:  # No ANALYZE, as on mcode's own ledger.
        plan = [
            row[3]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN " + mcode_hooks._NEWEST_QUERY, (19_900, 20_000)
            )
        ]
        held = mcode_hooks._first_held(conn, 19_900, 20_000)
    assert any("USING INTEGER PRIMARY KEY" in step for step in plan)
    assert not any(step.startswith("SCAN") for step in plan)
    assert held == 20_000


def test_a_backlog_over_the_cap_is_left_to_stop(
    tmp_path, data_dir, monkeypatch, capsys
):
    """One hook must not scan or spool an unbounded suffix: past the ceiling
    PostToolUse skips its drain and Stop sends the rows."""
    db = data_dir / mcode_hooks.LEDGER
    # The real SIGALRM would make this depend on how loaded the machine
    # running the suite is; the deadline is tested by the simulated timeouts.
    monkeypatch.setattr(mcode_hooks, "TIMEOUT_SECONDS", 60)
    hook("session-start", monkeypatch, capsys)
    add_row(db, repeat=mcode_hooks.MID_TURN_BACKLOG_MAX + 1)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    assert spool_files(tmp_path) == []

    hook("stop", monkeypatch, capsys)
    hook("stop", monkeypatch, capsys)
    assert sorted(row_of(r) for r in completions(tmp_path)) == list(
        range(1, mcode_hooks.MID_TURN_BACKLOG_MAX + 2)
    )


def test_a_row_committed_between_the_two_reads_is_left_to_stop(
    tmp_path, monkeypatch, capsys, clock
):
    """On a rollback-journal ledger the reader keeps no snapshot: a row mcode
    commits after the hold query must not slip into the pages of the same
    drain, or the hook would spool a row it never decided to hold."""
    directory = tmp_path / "profile"
    db = directory / "v2" / "sqlite" / "runtime-state.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=delete")
        conn.executescript(DDL)
    # The real SIGALRM would make this depend on how loaded the machine
    # running the suite is; the deadline is tested by the simulated timeouts.
    monkeypatch.setattr(mcode_hooks, "TIMEOUT_SECONDS", 60)
    use(directory, monkeypatch)
    hook("session-start", monkeypatch, capsys)  # Cursor at 0.
    unturned = add_row(db, turn=None)  # Never held, so the drain has work.
    real = mcode_hooks._first_held

    def inserting(conn, cursor, upper, pending=()):
        held = real(conn, cursor, upper, pending)
        add_row(db)  # mcode commits a row between the two reads.
        return held

    monkeypatch.setattr(mcode_hooks, "_first_held", inserting)
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    monkeypatch.setattr(mcode_hooks, "_first_held", real)

    # The committed row is the newest of its turn: only Stop may send it.
    assert [row_of(r) for r in completions(tmp_path)] == [unturned]
    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [unturned, unturned + 1]


def test_no_row_is_sent_twice_by_post_tool_use_then_stop(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    rows = [add_row(db) for _ in range(5)]
    for index in range(5):
        hook(
            "post-tool-use",
            monkeypatch,
            capsys,
            duration_ms=1,  # A finished call holds nothing back.
            tool_name="read",
            tool_use_id=f"t{index}",
        )
        add_row(db)
        tick(clock)
        if index:  # Each call reports the rows before the newest one.
            assert [row_of(r) for r in completions(tmp_path)] == list(
                range(1, index + 5)
            )
    hook("stop", monkeypatch, capsys)
    hook("stop", monkeypatch, capsys)

    sent = [row_of(r) for r in completions(tmp_path)]
    assert sent == rows + [rows[-1] + index + 1 for index in range(5)]
    assert len(set(sent)) == len(sent)


def test_a_post_tool_use_timeout_keeps_the_batches_it_spooled(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """The hook's time budget is unchanged: a PostToolUse drain that runs out
    mid-way saves the cursor of what it spooled and sends nothing twice."""
    db = data_dir / mcode_hooks.LEDGER
    # The budget is simulated below; the real SIGALRM would make this depend
    # on how loaded the machine running the suite is.
    monkeypatch.setattr(mcode_hooks, "TIMEOUT_SECONDS", 60)
    hook("session-start", monkeypatch, capsys)  # Cursor at 0.
    add_row(db, repeat=250)
    add_row(db, turn="turn_2")  # The newest of its session: held.
    hook("pre-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t")
    records = mcode_hooks._row_records
    converted = []

    def converting(row, *args):
        converted.append(row[0])
        if len(converted) > mcode_hooks.DRAIN_ROWS:  # The budget ends in page 2.
            raise TimeoutError()  # What SIGALRM raises in main().

        return records(row, *args)

    monkeypatch.setattr(mcode_hooks, "_row_records", converting)
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=1,
        tool_name="read",
        tool_use_id="t",
    )
    monkeypatch.setattr(mcode_hooks, "_row_records", records)

    assert sorted(row_of(r) for r in completions(tmp_path)) == list(range(1, 101))
    assert state()["cursor"] == 100
    # The call it finished is saved before the drain, so the timeout lost it not.
    (tool,) = state()["tools"]
    assert tool["row_id"] == 250 and tool["duration_ms"] == 1

    tick(clock)
    hook("post-tool-use", monkeypatch, capsys, tool_name="bash", tool_use_id="t2")
    # Row 250 is still the newest of its turn: its call goes out with Stop.
    assert sorted(row_of(r) for r in completions(tmp_path)) == list(range(1, 250))
    hook("stop", monkeypatch, capsys)
    assert sorted(row_of(r) for r in completions(tmp_path)) == list(range(1, 252))
    (read,) = [r for r in decisions(tmp_path) if r["tool_name"] == "read"]
    assert row_of(read) == 250 and read["duration_ms"] == "1"
    assert state()["tools"] == []


def test_a_post_tool_use_timeout_before_the_first_batch_keeps_the_call(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """A drain that runs out before it spools anything must not lose the call
    PostToolUse just finished: the state is saved before the drain."""
    db = data_dir / mcode_hooks.LEDGER
    monkeypatch.setattr(mcode_hooks, "TIMEOUT_SECONDS", 60)
    hook("session-start", monkeypatch, capsys)
    asked = add_row(db)
    tool = {"tool_name": "read", "tool_use_id": "toolu_1"}
    hook("pre-tool-use", monkeypatch, capsys, **tool)
    newest = add_row(db)
    records = mcode_hooks._row_records

    def timing_out(*args):
        raise TimeoutError()  # What SIGALRM raises in main().

    monkeypatch.setattr(mcode_hooks, "_row_records", timing_out)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=42, **tool)
    tick(clock)
    # A call with no PreToolUse is staged by PostToolUse alone.
    hook("post-tool-use", monkeypatch, capsys, tool_name="bash", tool_use_id="t2")
    monkeypatch.setattr(mcode_hooks, "_row_records", records)

    assert spool_files(tmp_path) == []
    assert state()["cursor"] == 0
    staged = {entry["tool_name"]: entry for entry in state()["tools"]}
    assert staged["read"]["row_id"] == asked
    assert staged["read"]["duration_ms"] == 42
    assert staged["bash"]["row_id"] == newest

    hook("stop", monkeypatch, capsys)
    assert [(r["tool_name"], r.get("duration_ms")) for r in decisions(tmp_path)] == [
        ("read", "42"),
        ("bash", None),
    ]


# ------------------------------------------------ mid-turn reporting, round 4


def test_an_in_flight_call_holds_its_row_until_its_own_post_tool_use(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """A long tool staged on an older row of the turn keeps that row from the
    mid-turn drain: a newer row in the same turn is not enough to send it."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    asked = add_row(db)
    long_tool = {"tool_name": "read", "tool_use_id": "toolu_long"}
    hook("pre-tool-use", monkeypatch, capsys, **long_tool)
    newest = add_row(db)  # Same turn: `asked` is no longer the newest row.
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=5,
        tool_name="bash",
        tool_use_id="t2",
    )
    # Another tool's PostToolUse drains; the long call is still running.
    assert spool_files(tmp_path) == []

    tick(clock)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=9000, **long_tool)
    # Its own PostToolUse reports the row that asked for it, once, in full.
    assert [row_of(r) for r in completions(tmp_path)] == [asked]
    (read,) = decisions(tmp_path)
    assert row_of(read) == asked and read["duration_ms"] == "9000"

    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [asked, newest]
    (read,) = [r for r in decisions(tmp_path) if r["tool_name"] == "read"]
    assert row_of(read) == asked and read["duration_ms"] == "9000"


def test_a_duplicate_post_tool_use_neither_rebinds_nor_resends_its_call(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """The mid-turn drain keeps a spooled call's staged entry as its binding,
    so a duplicate PostToolUse finds it and does nothing."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    asked = add_row(db)
    tool = {"tool_name": "read", "tool_use_id": "toolu_1"}
    hook("pre-tool-use", monkeypatch, capsys, **tool)
    newest = add_row(db)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=42, **tool)
    assert [row_of(r) for r in completions(tmp_path)] == [asked]

    tick(clock)
    hook("post-tool-use", monkeypatch, capsys, duration_ms=42, **tool)  # A replay.
    hook("stop", monkeypatch, capsys)

    assert [row_of(r) for r in completions(tmp_path)] == [asked, newest]
    (read,) = decisions(tmp_path)  # Neither a second decision nor a newer row.
    assert row_of(read) == asked and read["duration_ms"] == "42"


def test_a_stamp_the_clock_left_behind_does_not_block_the_drain(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """NTP steps the clock back: a stamp in the future counts as elapsed, so
    the drain is not frozen until the clock catches up with it."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    first = add_row(db)
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=1,
        tool_name="read",
        tool_use_id="t1",
    )
    add_row(db)

    clock["ms"] -= 2 * mcode_hooks.DRAIN_INTERVAL_MS
    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=1,
        tool_name="read",
        tool_use_id="t2",
    )
    assert [row_of(r) for r in completions(tmp_path)] == [first]
    assert state()["drained_ms"] == clock["ms"]


def test_a_full_spool_leaves_the_mid_turn_drain_to_stop(
    tmp_path, data_dir, monkeypatch, capsys, clock
):
    """An offline client must not fill the shared spool with one file per row
    before Stop batches the turn."""
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    directory = tmp_path / ".tokenage" / "spool" / "otlp"
    directory.mkdir(parents=True)
    for index in range(mcode_hooks.MID_TURN_SPOOL_MAX + 1):
        (directory / f"{index}.json").write_text(mcode_hooks._payload([]))
    first = add_row(db)
    newest = add_row(db)

    hook(
        "post-tool-use",
        monkeypatch,
        capsys,
        duration_ms=1,
        tool_name="read",
        tool_use_id="t1",
    )
    assert len(spool_files(tmp_path)) == mcode_hooks.MID_TURN_SPOOL_MAX + 1
    assert state()["cursor"] == 0

    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [first, newest]


def test_a_busy_ledger_after_spooling_keeps_the_mid_turn_checkpoint(
    tmp_path, data_dir, monkeypatch, capsys
):
    db = data_dir / mcode_hooks.LEDGER
    hook("session-start", monkeypatch, capsys)
    first = add_row(db, ts=1_796_585_618_821)
    second = add_row(db)
    real = mcode_hooks._mark

    def busy_after_spool(conn, row_id):
        if spool_files(tmp_path):
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        return real(conn, row_id)

    with monkeypatch.context() as patch:
        patch.setattr(mcode_hooks, "_mark", busy_after_spool)
        hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")

    assert state()["cursor"] == first
    assert state()["mark"] == [SESSION, 1_796_585_618_821]
    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [first, second]


def test_a_writer_lock_makes_the_mid_turn_drain_skip_without_waiting(
    tmp_path, monkeypatch, capsys
):
    """A writer holding the ledger must not push PostToolUse past its budget:
    the drain gives up at once and leaves the rows to a later hook or to Stop,
    and the call it finished stays saved."""
    directory = tmp_path / "profile"
    db = directory / "v2" / "sqlite" / "runtime-state.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=delete")
        conn.executescript(DDL)
    use(directory, monkeypatch)
    hook("session-start", monkeypatch, capsys)  # Cursor at 0.
    unturned = add_row(db, turn=None)  # Never held, so the drain has work.
    turned = add_row(db)  # The row the call below is staged on.
    real = mcode_hooks._first_held
    writer = sqlite3.connect(db, isolation_level=None)

    def locking(conn, cursor, upper, pending=()):
        writer.execute("BEGIN EXCLUSIVE")  # mcode writes its ledger mid-hook.
        return real(conn, cursor, upper, pending)

    monkeypatch.setattr(mcode_hooks, "_first_held", locking)
    started = time.monotonic()
    hook("post-tool-use", monkeypatch, capsys, tool_name="read", tool_use_id="t1")
    elapsed = time.monotonic() - started
    monkeypatch.setattr(mcode_hooks, "_first_held", real)
    writer.execute("ROLLBACK")
    writer.close()

    assert elapsed < mcode_hooks.TIMEOUT_SECONDS / 2  # Well under the budget.
    assert spool_files(tmp_path) == []
    (staged,) = state()["tools"]  # The state was saved before the drain.
    assert staged["tool_name"] == "read" and staged["row_id"] == turned

    hook("stop", monkeypatch, capsys)
    assert [row_of(r) for r in completions(tmp_path)] == [unturned, turned]
