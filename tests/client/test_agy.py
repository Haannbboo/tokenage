"""Antigravity: plugin install, the six hooks and the OTLP spool."""

import fcntl
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from client import agy_hooks, event_spool, hooks, otlp_spool, setup
from client.agents import DONE, FAILED, SKIPPED, agy
from protocol.events import SpoolReport

ENDPOINT = "https://collector.example/otlp/v1/logs"
CONVERSATION = "0172d8d4-4674-4b86-87b9-f26d71cdb314"
SECRET = "TOP-SECRET"


@pytest.fixture(autouse=True)
def isolated_client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / ".tokenage"))
    monkeypatch.setenv("TOKENAGE_BIN_DIR", str(tmp_path / "bin dir"))
    for key in ("GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    from client.auth import save_credentials

    save_credentials(
        {"server_url": "https://collector.example", "ingest_token": "fake-ingest"}
    )


@pytest.fixture
def clock(monkeypatch):
    now = {"ms": 1_800_000_000_000}
    monkeypatch.setattr(agy_hooks.time, "time_ns", lambda: now["ms"] * 1_000_000)
    return now


def target(tmp_path) -> Path:
    return tmp_path / ".gemini" / "config" / "plugins" / "tokenage"


def run(event, payload, monkeypatch, capsys) -> str:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    assert hooks.main(["agy", event]) == 0
    return capsys.readouterr().out


def planner(step, tools=(), **extra):
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-11-25T07:24:32Z",
        "model": "gemini-3.8-flash-low",
        "input_tokens": 16009,
        "cache_read_tokens": 7,
        "output_tokens": 40,
        "content": f"{SECRET} content",
        "thinking": f"{SECRET} thinking",
        "tool_calls": [{"name": n, "args": {"cmd": SECRET}} for n in tools],
        **extra,
    }


def write_transcript(tmp_path, rows) -> Path:
    path = tmp_path / f"{SECRET}-dir" / "transcript_full.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def base(transcript=None, **extra):
    payload = {"conversationId": CONVERSATION, "lastUserInput": SECRET, **extra}
    if transcript is not None:
        payload["transcriptPath"] = str(transcript)
    return payload


def tool(call_id, name):
    return {"toolCall": {"id": call_id, "name": name, "args": {"cmd": SECRET}}}


def call_digest(call_id, conversation=CONVERSATION):
    return hashlib.sha256(f"{conversation}\0{call_id}".encode()).hexdigest()[:32]


def spooled() -> list[dict]:
    paths = sorted(agy_hooks.otlp_dir().glob("*.json"), key=lambda p: p.stat().st_mtime)
    return [json.loads(path.read_text()) for path in paths]


def records(payload) -> list[dict]:
    (resource,) = payload["resourceLogs"]
    (scope,) = resource["scopeLogs"]
    return [
        {a["key"]: next(iter(a["value"].values())) for a in record["attributes"]}
        | {"_time": record["timeUnixNano"]}
        for record in scope["logRecords"]
    ]


def sign_in(server="https://other.example", token="other-ingest") -> str:
    from client.auth import save_credentials

    save_credentials({"server_url": server, "ingest_token": token})
    return agy_hooks.binding()


def append(transcript, *rows) -> None:
    with transcript.open("a") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def spool(text='{"resourceLogs":[]}', limit=10) -> bool:
    return agy_hooks._spool(
        agy_hooks.otlp_dir(), text, limit, bound=agy_hooks.binding()
    )


def state() -> dict:
    (path,) = agy_hooks.state_dir().glob("*.json")
    return json.loads(path.read_text())


# ---------------------------------------------------------------- plugin


def test_configure_installs_private_plugin_without_token(tmp_path):
    directory = target(tmp_path)
    assert agy.configure(directory, ENDPOINT, "fake-ingest") == DONE
    assert agy.configure(directory, ENDPOINT, "fake-ingest") == DONE
    from client.paths import client_version

    manifest = json.loads((directory / "plugin.json").read_text())
    assert manifest == {
        "name": "tokenage",
        "version": client_version(),
        "author": "tokenage",
    }
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    registered = json.loads((directory / "hooks.json").read_text())["tokenage"]
    launcher = f"'{tmp_path}/bin dir/tokenage'"
    for name, event in {
        "SessionStart": "session-start",
        "PreInvocation": "pre-invocation",
        "PostInvocation": "post-invocation",
        "Stop": "stop",
    }.items():
        assert registered.pop(name) == [
            {"type": "command", "command": f"{launcher} hook agy {event}", "timeout": 5}
        ]
    for name, event in {
        "PreToolUse": "pre-tool-use",
        "PostToolUse": "post-tool-use",
    }.items():
        assert registered.pop(name) == [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{launcher} hook agy {event}",
                        "timeout": 5,
                    }
                ],
            }
        ]
    assert registered == {}
    assert sorted(p.name for p in directory.iterdir()) == ["hooks.json", "plugin.json"]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for path in directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert "fake-ingest" not in path.read_text()
    # Antigravity's own files are never created or touched.
    assert sorted(p.name for p in directory.parent.parent.iterdir()) == ["plugins"]
    # No endpoint is stored anywhere: the hooks follow the signed-in collector.
    assert not (tmp_path / ".tokenage" / "run" / "agy_wiring.json").exists()
    health = setup.read_agent_states(ENDPOINT)["agy"]
    assert health["status"] == "ready" and health["configured_endpoint"] == ENDPOINT
    assert setup.read_agent_states(None)["agy"]["status"] == "configured"


@pytest.mark.parametrize("version", ["", "1.2", "1.2.3-dev", OSError()])
def test_plugin_version_is_always_a_strict_version(tmp_path, monkeypatch, version):
    def client_version():
        if isinstance(version, Exception):
            raise version
        return version

    monkeypatch.setattr(agy, "client_version", client_version)
    assert agy.configure(target(tmp_path), ENDPOINT) == DONE
    manifest = json.loads((target(tmp_path) / "plugin.json").read_text())
    assert manifest["version"] == "0.1.0"


def test_configure_does_not_echo_endpoint_credentials(tmp_path, capsys):
    endpoint = "https://user:secret@collector.example/secret/v1/logs?token=secret"
    assert agy.configure(target(tmp_path), endpoint, "fake-ingest") == DONE
    output = capsys.readouterr()
    assert "secret" not in output.out + output.err


def test_disabled_in_antigravity_config_is_not_configured(tmp_path):
    directory = target(tmp_path)
    assert agy.configure(directory, ENDPOINT) == DONE
    config = directory.parent.parent / "config.json"
    config.write_text(json.dumps({"plugins": {"tokenage": {"enabled": True}}}))
    assert setup.read_agent_states(ENDPOINT)["agy"]["configured"] is True
    content = json.dumps({"plugins": {"tokenage": {"enabled": False}}})
    config.write_text(content)
    health = setup.read_agent_states(ENDPOINT)["agy"]
    assert health["configured"] is False and health["status"] == "missing_config"
    assert health["configured_endpoint"] is None
    assert config.read_text() == content


def test_configure_does_not_claim_a_disabled_plugin_is_wired(tmp_path, capsys):
    directory = target(tmp_path)
    config = directory.parent.parent / "config.json"
    config.parent.mkdir(parents=True)
    content = json.dumps({"plugins": {"tokenage": {"enabled": False}}})
    config.write_text(content)
    assert agy.configure(directory, ENDPOINT) == SKIPPED
    assert "agy plugin enable tokenage" in capsys.readouterr().err
    assert config.read_text() == content
    assert setup.wire_agents(logs_endpoint=ENDPOINT, token=None, agents=["agy"]) == []
    assert "wiring agy skipped" in capsys.readouterr().err
    # The files are in place, so enabling it is all that is left to do.
    config.write_text(json.dumps({"plugins": {"tokenage": {"enabled": True}}}))
    assert setup.read_agent_states(ENDPOINT)["agy"]["status"] == "ready"


@pytest.mark.parametrize("name", ["plugin.json", "hooks.json"])
@pytest.mark.parametrize("content", ['{"secret":', "[]", "null", '{"name": "other"}'])
def test_malformed_plugin_files_are_not_configured(tmp_path, name, content):
    directory = target(tmp_path)
    assert setup.read_agent_states(ENDPOINT)["agy"]["status"] == "missing_config"
    assert agy.configure(directory, ENDPOINT) == DONE
    (directory / name).write_text(content)
    assert setup.read_agent_states(ENDPOINT)["agy"]["configured"] is False
    if name == "hooks.json":
        assert agy.configure(directory, ENDPOINT) == DONE  # The author still matches.
        assert setup.read_agent_states(ENDPOINT)["agy"]["status"] == "ready"
    else:
        assert agy.configure(directory, ENDPOINT) == FAILED
        assert (directory / name).read_text() == content


def test_symlinks_are_refused(tmp_path, capsys):
    directory = target(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    directory.parent.mkdir(parents=True)
    directory.symlink_to(elsewhere, target_is_directory=True)
    assert agy.configure(directory, ENDPOINT) == FAILED
    assert "left unchanged" in capsys.readouterr().err
    assert list(elsewhere.iterdir()) == []
    assert setup.read_agent_states(ENDPOINT)["agy"]["configured"] is False
    assert agy.disable(directory, ENDPOINT) == FAILED
    assert directory.is_symlink() and elsewhere.is_dir()

    directory.unlink()
    directory.mkdir()
    private = tmp_path / "private.json"
    private.write_text("private")
    for name in ("hooks.json", "plugin.json"):
        (directory / name).symlink_to(private)
        assert agy.configure(directory, ENDPOINT) == FAILED
        assert agy.disable(directory, ENDPOINT) == FAILED
        assert private.read_text() == "private"
        assert sorted(p.name for p in directory.iterdir()) == [name]
        (directory / name).unlink()


@pytest.mark.parametrize("endpoint", [ENDPOINT, None, "https://other.example"])
def test_disable_removes_only_what_tokenage_wrote(tmp_path, capsys, endpoint):
    directory = target(tmp_path)
    assert agy.disable(directory, endpoint) == SKIPPED  # Nothing installed.
    assert agy.configure(directory, ENDPOINT) == DONE
    (directory / "notes.txt").write_text("mine")
    states = agy_hooks.state_dir()
    states.mkdir(parents=True)
    (states / "x.json").write_text("{}")
    (states / "x.lock").write_text("")
    (states / "busy.lock").write_text("")
    busy = os.open(states / "busy.lock", os.O_RDWR)
    fcntl.flock(busy, fcntl.LOCK_EX)  # A hook that is running right now.
    try:
        # The directory is tokenage's own, whatever collector it was wired for.
        assert agy.disable(directory, endpoint) == DONE
    finally:
        os.close(busy)
    assert [p.name for p in directory.iterdir()] == ["notes.txt"]
    assert (directory / "notes.txt").read_text() == "mine"
    assert [p.name for p in states.iterdir()] == ["busy.lock"]

    (directory / "notes.txt").unlink()
    assert agy.configure(directory, ENDPOINT) == DONE
    assert agy.disable(directory, endpoint) == DONE
    assert not directory.exists() and directory.parent.is_dir()
    assert agy.disable(directory, endpoint) == SKIPPED


@pytest.mark.parametrize("blocked", ["hooks.json", "plugin.json"])
def test_disable_keeps_the_ownership_marker_on_failure(
    tmp_path, monkeypatch, capsys, blocked
):
    directory = target(tmp_path)
    assert agy.configure(directory, ENDPOINT) == DONE
    unlink = Path.unlink

    def fail(path, *args, **kwargs):
        if path == directory / blocked:
            raise PermissionError()
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as attempt:
        attempt.setattr(Path, "unlink", fail)
        assert agy.disable(directory, ENDPOINT) == FAILED
    assert (directory / "plugin.json").is_file()
    assert (directory / "hooks.json").is_file() is (blocked == "hooks.json")
    detail = "left unchanged" if blocked == "hooks.json" else "removed hooks.json"
    assert detail in capsys.readouterr().err
    assert agy.disable(directory, ENDPOINT) == DONE
    assert not directory.exists()


def test_a_plugin_tokenage_did_not_install_is_left_alone(tmp_path, capsys):
    directory = target(tmp_path)
    directory.mkdir(parents=True)
    foreign = {
        "plugin.json": json.dumps({"name": "tokenage"}),
        "hooks.json": json.dumps({"tokenage": {"Stop": [{"command": "other"}]}}),
    }
    for name, content in foreign.items():
        (directory / name).write_text(content)
    assert agy.configure(directory, ENDPOINT) == FAILED
    assert "left unchanged" in capsys.readouterr().err
    assert agy.disable(directory, ENDPOINT) == SKIPPED
    assert {p.name: p.read_text() for p in directory.iterdir()} == foreign

    # Matching commands cannot claim a plugin without the author marker.
    hooks_file = directory / "hooks.json"
    hooks_file.write_text(json.dumps(agy.hooks_document()))
    assert not agy.state(directory)
    assert agy.configure(directory, ENDPOINT) == FAILED
    assert agy.disable(directory, ENDPOINT) == SKIPPED
    assert json.loads(hooks_file.read_text()) == agy.hooks_document()


@pytest.mark.parametrize("event", [*agy._FLAT, *agy._GROUPED])
def test_status_requires_a_handler_for_every_event(tmp_path, event):
    directory = target(tmp_path)
    assert agy.configure(directory, ENDPOINT) == DONE
    (directory / "hooks.json").write_text(json.dumps({"tokenage": {}}))
    assert not agy.state(directory)
    definition = agy.hooks_document()
    definition["tokenage"][event] = [{"command": "foreign", "other": " hook agy "}]
    (directory / "hooks.json").write_text(json.dumps(definition))
    assert not agy.state(directory)


@pytest.mark.parametrize(
    ("handler_type", "command"),
    [
        ("other", "tokenage hook agy stop"),
        ("command", "tokenage hook agy session-start"),
        ("command", "tokenage hook agy stop extra"),
        ("command", "'tokenage hook agy stop"),
    ],
)
def test_status_validates_the_handler_type_and_event(tmp_path, handler_type, command):
    directory = target(tmp_path)
    assert agy.configure(directory, ENDPOINT) == DONE
    assert agy.state(directory)  # The installed launcher path is shell-quoted.
    definition = agy.hooks_document()
    definition["tokenage"]["Stop"] = [{"type": handler_type, "command": command}]
    (directory / "hooks.json").write_text(json.dumps(definition))
    assert not agy.state(directory)


def test_configure_reports_a_partial_write(tmp_path, monkeypatch, capsys):
    write = agy._write_atomic

    def fail_hooks(path, text):
        if path.name == "hooks.json":
            raise OSError()
        write(path, text)

    directory = target(tmp_path)
    monkeypatch.setattr(agy, "_write_atomic", fail_hooks)
    assert agy.configure(directory, ENDPOINT) == FAILED
    assert json.loads((directory / "plugin.json").read_text())["author"] == "tokenage"
    assert "plugin.json written, hooks.json update failed" in capsys.readouterr().err
    assert not agy.state(directory)


def test_setup_registers_agy_and_finds_it_off_path(tmp_path, monkeypatch):
    assert setup.AGENT_MODULES["agy"] is agy
    assert setup.agent_targets()["agy"] == str(target(tmp_path))
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup.agent_path("agy") is None
    binary = tmp_path / ".gemini" / "antigravity-cli" / "bin" / "agy"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    binary.chmod(0o700)
    assert setup.agent_path("agy") == str(binary)
    local = tmp_path / ".local" / "bin" / "agy"
    local.parent.mkdir(parents=True)
    local.mkdir()
    assert setup.agent_path("agy") == str(binary)
    local.rmdir()
    local.write_text("")
    assert setup.agent_path("agy") == str(binary)
    local.chmod(0o700)
    assert setup.agent_path("agy") == str(local)
    assert setup.installed_agents() == ["agy"]


def test_setup_disable_and_logout_clear_the_otlp_spool(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    for clear in (
        lambda: setup.run_setup(disable=True),
        lambda: __import__("client.auth").auth.logout(keep_agents=True),
    ):
        assert spool()
        assert list(agy_hooks.otlp_dir().iterdir())
        monkeypatch.setattr(
            "client.auth._revoke_logout_device", lambda credentials: True
        )
        clear()
        assert list(agy_hooks.otlp_dir().iterdir()) == []


# ----------------------------------------------------------------- hooks


def test_hook_module_imports_only_the_standard_library(tmp_path):
    code = (
        "import sys, io\n"
        "from client import agy_hooks\n"
        "for event in agy_hooks.EVENTS:\n"
        '    sys.stdin = io.StringIO(\'{"conversationId": "c1", "cwd": "/"}\')\n'
        "    agy_hooks.main([event])\n"
        # protocol.provider is standard library only; the other schemas are not.
        "heavy = {'pydantic', 'httpx', 'yaml', 'src', 'client.auth',\n"
        "         'protocol.events', 'protocol.device_status', 'protocol.usage_report'}\n"
        "print(sorted(heavy & {m.split('.')[0] for m in sys.modules} | "
        "heavy & set(sys.modules)), file=sys.stderr)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "TOKENAGE_HOME": str(tmp_path / ".tokenage")},
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.strip() == "[]"
    assert result.stdout == "{}\n" * 5  # Every event but pre-tool-use.


@pytest.mark.parametrize("event", agy_hooks.EVENTS)
@pytest.mark.parametrize(
    "raw",
    [
        "{",
        "[]",
        "{}",
        '{"conversationId": 1}',
        '{"conversationId": "bad id/../x"}',
        json.dumps(
            {
                "conversationId": CONVERSATION,
                "cwd": "/",
                "transcriptPath": "/missing",
                "toolCall": {"id": "t1", "name": "run_command"},
            }
        ),
    ],
)
def test_stdout_contract_holds_even_on_errors(event, raw, monkeypatch, capsys):
    # Any stdout from PreToolUse, even "{}", makes Antigravity deny the tool.
    expected = "" if event == "pre-tool-use" else "{}\n"
    assert run(event, raw, monkeypatch, capsys) == expected


def test_stdout_contract_holds_when_the_handler_raises(monkeypatch, capsys):
    def boom(event):
        raise RuntimeError("boom")

    monkeypatch.setattr(agy_hooks, "_handle", boom)
    assert run("pre-tool-use", base(), monkeypatch, capsys) == ""
    assert run("stop", base(), monkeypatch, capsys) == "{}\n"
    assert hooks.main(["agy"]) == 0 and capsys.readouterr().out == "{}\n"


def test_session_start_spools_a_report_the_event_spool_delivers(
    tmp_path, monkeypatch, capsys
):
    cwd = tmp_path / "orchard"
    cwd.mkdir()
    payload = base(cwd=str(cwd), transcriptPath=f"/{SECRET}/transcript")
    assert run("session-start", payload, monkeypatch, capsys) == "{}\n"
    (path,) = event_spool.spool_dir().glob("*.json")
    body = path.read_text()
    assert SpoolReport.model_validate_json(body).model_dump(exclude={"ts"}) == {
        "schema_version": 1,
        "agent": "agy",
        "session_id": CONVERSATION,
        "project": "orchard",
    }
    assert SECRET not in body and str(tmp_path) not in body
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.name.split(".")[-2] == event_spool._identity()[2]

    posted = []
    monkeypatch.setattr(
        event_spool.httpx,
        "post",
        lambda url, **kw: posted.append(kw["json"]) or httpx.Response(200),
    )
    assert event_spool.drain_once()
    assert posted[0]["events"][0]["agent"] == "agy"
    assert not list(event_spool.spool_dir().glob("*.json"))


def test_signed_out_hooks_write_no_spool(tmp_path, monkeypatch, capsys):
    from client.auth import clear_credentials

    clear_credentials()
    transcript = write_transcript(tmp_path, [planner(1)])
    assert run("session-start", base(cwd=str(tmp_path)), monkeypatch, capsys) == "{}\n"
    assert run("post-invocation", base(transcript), monkeypatch, capsys) == "{}\n"
    assert not event_spool.spool_dir().exists()
    assert state()["last_step_index"] == 1  # Never replayed to a later login.


def test_invocation_with_tools_emits_one_payload(tmp_path, monkeypatch, capsys, clock):
    transcript = write_transcript(tmp_path, [{"type": "USER_INPUT", "step_index": 0}])
    start = clock["ms"]
    run("pre-invocation", base(invocationNum=0, initialNumSteps=0), monkeypatch, capsys)
    assert state()["pending_invocation"] == {
        "invocation_num": 0,
        "initial_num_steps": 0,
        "started_at_ms": start,
        "first_tool_ts_ms": None,
        "first_tool_step_index": None,
    }
    clock["ms"] += 1200  # The model answers...
    assert (
        run("pre-tool-use", base(**tool("t1", "run_command")), monkeypatch, capsys)
        == ""
    )
    clock["ms"] += 5000  # ...and its tool runs for five seconds.
    run("post-tool-use", base(**tool("t1", "run_command")), monkeypatch, capsys)
    assert state()["pending_tools"] == [
        {
            "call_id": call_digest("t1"),
            "tool_name": "run_command",
            "ts_ms": start + 1200,
            "duration_ms": 5000,
        }
    ]
    with transcript.open("a") as stream:
        row = planner(1, ["run_command", "view_file"], cache_creation_tokens=3)
        stream.write(json.dumps(row) + "\n")
    clock["ms"] += 10
    run("post-invocation", base(transcript), monkeypatch, capsys)

    (payload,) = spooled()
    attributes = payload["resourceLogs"][0]["resource"]["attributes"]
    assert attributes == [
        {"key": "service.name", "value": {"stringValue": "agy"}},
        {"key": "session.id", "value": {"stringValue": CONVERSATION}},
    ]
    now_ns = str(clock["ms"] * 1_000_000)
    raw = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    assert {r["observedTimeUnixNano"] for r in raw} == {now_ns}
    hooked, denied, completed = records(payload)
    message = f"{CONVERSATION}:1"
    assert hooked == {
        "event.name": "agy.tool_decision",
        "session.id": CONVERSATION,
        "message.id": message,
        "call_id": call_digest("t1"),
        "tool_name": "run_command",
        "duration_ms": "5000",
        "_time": str((start + 1200) * 1_000_000),
    }
    # Named by the transcript but never hooked: a stable synthetic id.
    assert denied["call_id"] == call_digest("1:1")
    assert denied["tool_name"] == "view_file" and "duration_ms" not in denied
    assert completed == {
        "event.name": "agy.invocation_completed",
        "session.id": CONVERSATION,
        "message.id": message,
        "model": "gemini-3.8-flash-low",
        "provider": "google",
        "input_tokens": "16009",
        "cache_read_tokens": "7",
        "output_tokens": "40",
        "cache_creation_tokens": "3",
        "duration_ms": "1200",  # Latency stops at the first tool call.
        "http.response.status_code": "200",
        "_time": "1795591472000000000",  # created_at
    }
    after = state()
    assert after["last_step_index"] == 1 and after["pending_invocation"] is None
    assert after["pending_tools"] == [] and "tool_starts" not in after
    assert after["transcript_inode"] == transcript.stat().st_ino
    assert after["byte_offset"] == transcript.stat().st_size

    run("stop", base(transcript), monkeypatch, capsys)  # Nothing new to send.
    assert len(spooled()) == 1


@pytest.mark.parametrize("created_at", ["2027-01-15T08:00:00.700Z", None])
@pytest.mark.parametrize("with_tool", [False, True])
def test_latency_is_stable_on_redelivery_with_a_new_row(
    tmp_path, monkeypatch, capsys, clock, created_at, with_tool
):
    names = ["Read"] if with_tool else []
    transcript = write_transcript(tmp_path, [planner(1, names, created_at=created_at)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 1000
    if with_tool:
        run("pre-tool-use", base(**tool("first", "Read")), monkeypatch, capsys)
    with monkeypatch.context() as interrupted:
        # Simulate an alarm after spooling and before the cursor write.
        write = agy_hooks._write_atomic

        def fail_state(path, value):
            if path.parent == agy_hooks.state_dir():
                raise TimeoutError
            write(path, value)

        interrupted.setattr(agy_hooks, "_write_atomic", fail_state)
        run("post-invocation", base(transcript), monkeypatch, capsys)

    clock["ms"] += 1000
    append(transcript, planner(2))
    run("stop", base(transcript), monkeypatch, capsys)
    # Both spool writes can have the same mtime. The retry includes the new row.
    batches = [
        [r for r in records(payload) if r["event.name"] == "agy.invocation_completed"]
        for payload in spooled()
    ]
    (first,), (second, new) = sorted(batches, key=len)
    assert first["message.id"] == second["message.id"] == f"{CONVERSATION}:1"
    assert new["message.id"] == f"{CONVERSATION}:2"
    assert "duration_ms" not in new
    if with_tool:
        assert first["duration_ms"] == second["duration_ms"] == "1000"
    else:
        assert all("duration_ms" not in record for record in (first, second))
    if created_at:
        assert first == second and first["_time"] == "1800000000700000000"
    assert "cache_creation_tokens" not in first


def test_resumed_conversation_does_not_replay_history(
    tmp_path, monkeypatch, capsys, clock
):
    history = [planner(1), planner(3, ["run_command"]), planner(5)]
    transcript = write_transcript(tmp_path, history)
    boundary = transcript.stat().st_size
    with transcript.open("a") as stream:
        stream.write('{"type":"USER_INPUT"')
    run("pre-invocation", base(transcript, initialNumSteps=6), monkeypatch, capsys)
    assert state()["last_step_index"] == 5
    assert state()["byte_offset"] == boundary
    assert state()["transcript_inode"] == transcript.stat().st_ino
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert spooled() == []  # PostInvocation ran before the new step landed.
    assert state()["pending_invocation"] is not None

    with transcript.open("a") as stream:
        stream.write("}\n")
        stream.write(json.dumps(planner(7)) + "\n")
        stream.write(json.dumps(planner(8, status="RUNNING")) + "\n")
        stream.write(json.dumps(planner(9))[:40])  # Still being written.
    run("stop", base(transcript), monkeypatch, capsys)
    (payload,) = spooled()
    assert [r["message.id"] for r in records(payload)] == [f"{CONVERSATION}:7"]

    # A later invocation of a known conversation keeps its own cursor.
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    assert state()["last_step_index"] == 7


@pytest.mark.parametrize("initial", [None, True, "1", -1])
def test_history_flush_needs_a_trusted_baseline(tmp_path, monkeypatch, capsys, initial):
    transcript = write_transcript(tmp_path, [planner(1)])
    run("pre-tool-use", base(**tool("old", "Read")), monkeypatch, capsys)
    run("pre-invocation", base(initialNumSteps=initial), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    append(transcript, planner(2))
    run("stop", base(transcript), monkeypatch, capsys)
    assert spooled() == []
    assert state()["resync"] is True
    assert state()["last_step_index"] == 2
    assert state()["byte_offset"] == transcript.stat().st_size

    run("pre-invocation", base(transcript, initialNumSteps=3), monkeypatch, capsys)
    append(transcript, planner(3))
    run("stop", base(transcript), monkeypatch, capsys)
    (completed,) = records(spooled()[0])
    assert completed["message.id"] == f"{CONVERSATION}:3"


@pytest.mark.parametrize("oversized", [False, True])
def test_scan_checkpoints_bounded_progress(tmp_path, monkeypatch, capsys, oversized):
    first, second = planner(1), planner(2)
    first_end = len(json.dumps(first)) + 1
    noise = {"type": "USER_INPUT", "content": "x" * (3500 if oversized else 350)}
    budget = 1000
    monkeypatch.setattr(agy_hooks, "SCAN_MAX_BYTES", budget)
    transcript = write_transcript(tmp_path, [first, noise, second])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)

    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert state()["byte_offset"] < transcript.stat().st_size
    assert state()["byte_offset"] >= first_end
    for _ in range(6):
        before = state()["byte_offset"]
        if before == transcript.stat().st_size:
            break
        run("stop", base(transcript), monkeypatch, capsys)
        assert 0 < state()["byte_offset"] - before <= budget
    assert state()["byte_offset"] == transcript.stat().st_size
    assert [r["message.id"] for payload in spooled() for r in records(payload)] == [
        f"{CONVERSATION}:1",
        f"{CONVERSATION}:2",
    ]


@pytest.mark.parametrize("invalid", ["with space", "/some/path", "x" * 129, 1])
def test_invalid_metadata_is_dropped_without_losing_usage(
    tmp_path, monkeypatch, capsys, invalid
):
    valid = "pkg.tool:@a+b-c_10"
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("invalid", invalid)), monkeypatch, capsys)
    assert state()["pending_tools"] == []
    transcript = write_transcript(
        tmp_path, [planner(1, [invalid, valid], model=invalid)]
    )
    run("stop", base(transcript), monkeypatch, capsys)
    decision, completion = records(spooled()[0])
    assert decision["tool_name"] == valid
    assert "model" not in completion and completion["input_tokens"] == "16009"


def test_agy_message_id_stays_within_the_collector_limit(tmp_path, monkeypatch, capsys):
    conversation = "c" * 200
    step = 10**55 - 1
    transcript = write_transcript(tmp_path, [planner(step), planner(step + 1)])
    for value in (conversation, conversation + "c"):
        run(
            "pre-invocation",
            base(conversationId=value, initialNumSteps=0),
            monkeypatch,
            capsys,
        )
        run("stop", base(transcript, conversationId=value), monkeypatch, capsys)
    (payload,) = spooled()
    (completion,) = records(payload)
    assert completion["message.id"] == f"{conversation}:{step}"
    assert len(completion["message.id"]) == 256  # src.otlp.AGY_MAX_ID_LEN


def test_tokenless_steps_are_consumed_without_spooling(tmp_path, monkeypatch, capsys):
    row = planner(1, ["Read"])
    for key in agy_hooks.TOKEN_KEYS:
        row.pop(key, None)
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("tool-1", "Read")), monkeypatch, capsys)
    transcript = write_transcript(tmp_path, [row])
    run("stop", base(transcript), monkeypatch, capsys)
    assert spooled() == []
    assert state()["last_step_index"] == 1
    assert state()["byte_offset"] == transcript.stat().st_size
    assert state()["pending_tools"] == []
    append(transcript, planner(2))
    run("stop", base(transcript), monkeypatch, capsys)
    (completion,) = records(spooled()[0])
    assert completion["message.id"] == f"{CONVERSATION}:2"


def test_several_steps_pair_tools_by_name_and_report_latency_only_on_the_first(
    tmp_path, monkeypatch, capsys, clock
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("a", "view_file"), stepIdx=1), monkeypatch, capsys)
    run("post-tool-use", base(**tool("a", "view_file"), stepIdx=1), monkeypatch, capsys)
    for call_id, name in (("b", "run_command"), ("c", "extra")):
        run("pre-tool-use", base(**tool(call_id, name)), monkeypatch, capsys)
        run("post-tool-use", base(**tool(call_id, name)), monkeypatch, capsys)
    rows = [planner(1, ["view_file"]), planner(3, ["run_command", "grep_search"])]
    run("stop", base(write_transcript(tmp_path, rows)), monkeypatch, capsys)
    (payload,) = spooled()
    got = [
        (r["event.name"], r["message.id"], r.get("call_id")) for r in records(payload)
    ]
    assert got == [
        ("agy.tool_decision", f"{CONVERSATION}:1", call_digest("a")),
        ("agy.invocation_completed", f"{CONVERSATION}:1", None),
        ("agy.tool_decision", f"{CONVERSATION}:3", call_digest("b")),
        ("agy.tool_decision", f"{CONVERSATION}:3", call_digest("3:1")),
        ("agy.tool_decision", f"{CONVERSATION}:3", call_digest("c")),
        ("agy.invocation_completed", f"{CONVERSATION}:3", None),
    ]
    first, second = [r for r in records(payload) if "call_id" not in r]
    assert first["duration_ms"] == "0"
    assert "duration_ms" not in second


def test_tools_with_the_same_name_match_by_step_before_name(
    tmp_path, monkeypatch, capsys
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("by-name", "Read")), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("later", "Read"), stepIdx=2), monkeypatch, capsys)
    run(
        "post-tool-use", base(**tool("earlier", "Read"), stepIdx=1), monkeypatch, capsys
    )
    transcript = write_transcript(
        tmp_path, [planner(step, ["Read"]) for step in (1, 2, 3)]
    )
    run("stop", base(transcript), monkeypatch, capsys)
    assert [r["call_id"] for r in records(spooled()[0]) if "call_id" in r] == [
        call_digest("earlier"),
        call_digest("later"),
        call_digest("by-name"),
    ]


def test_flush_fallback_leaves_step_indexed_tools_pending(
    tmp_path, monkeypatch, capsys
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("indexed", "Edit"), stepIdx=5), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("plain", "Read")), monkeypatch, capsys)
    transcript = write_transcript(tmp_path, [planner(1, ["Read"])])
    run("stop", base(transcript), monkeypatch, capsys)
    assert [r["call_id"] for r in records(spooled()[0]) if "call_id" in r] == [
        call_digest("plain")
    ]
    (pending,) = state()["pending_tools"]
    assert (pending["call_id"], pending["tool_name"], pending["step_index"]) == (
        call_digest("indexed"),
        "Edit",
        5,
    )
    assert pending["duration_ms"] is None

    append(
        transcript,
        planner(4, ["Edit"]),
        {"type": "GENERIC", "step_index": 5, "status": "DONE"},
    )
    run("stop", base(transcript), monkeypatch, capsys)
    assert f"{CONVERSATION}:4" in {
        r["message.id"] for payload in spooled() for r in records(payload)
    }
    assert [r["call_id"] for r in records(spooled()[-1]) if "call_id" in r] == [
        call_digest("indexed")
    ]
    assert state()["pending_tools"] == []


def test_realistic_transcript_pairs_tools_and_latency_by_owning_step(
    tmp_path, monkeypatch, capsys, clock
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 850
    run(
        "pre-tool-use",
        base(**tool("call-1", "run_command"), stepIdx=2),
        monkeypatch,
        capsys,
    )
    clock["ms"] += 120
    run(
        "post-tool-use",
        base(**tool("call-1", "run_command"), stepIdx=2),
        monkeypatch,
        capsys,
    )
    clock["ms"] += 50
    run(
        "pre-tool-use",
        base(**tool("call-2", "read_file"), stepIdx=3),
        monkeypatch,
        capsys,
    )
    clock["ms"] += 35
    run(
        "post-tool-use",
        base(**tool("call-2", "read_file"), stepIdx=3),
        monkeypatch,
        capsys,
    )
    transcript = write_transcript(
        tmp_path,
        [
            {"type": "USER_INPUT", "step_index": 0},
            planner(1, ["run_command", "read_file"]),
            {"type": "GENERIC", "step_index": 2, "status": "DONE"},
            {"type": "GENERIC", "step_index": 3, "status": "DONE"},
            planner(4),
        ],
    )
    run("post-invocation", base(transcript), monkeypatch, capsys)

    first_records = records(spooled()[0])
    tool_decisions = [r for r in first_records if "call_id" in r]
    assert [
        (r["message.id"], r["tool_name"], r["call_id"], r.get("duration_ms"))
        for r in tool_decisions
    ] == [
        (f"{CONVERSATION}:1", "run_command", call_digest("call-1"), "120"),
        (f"{CONVERSATION}:1", "read_file", call_digest("call-2"), "35"),
    ]
    completions = {
        r["message.id"]: r.get("duration_ms")
        for r in first_records
        if "call_id" not in r
    }
    assert completions == {
        f"{CONVERSATION}:1": "850",
        f"{CONVERSATION}:4": None,
    }
    assert state()["pending_tools"] == []

    # A later invocation on the same transcript pairs stepIdx 7 with step 6.
    run("pre-invocation", base(initialNumSteps=5), monkeypatch, capsys)
    clock["ms"] += 420
    run(
        "pre-tool-use",
        base(**tool("call-3", "grep_search"), stepIdx=7),
        monkeypatch,
        capsys,
    )
    clock["ms"] += 80
    run(
        "post-tool-use",
        base(**tool("call-3", "grep_search"), stepIdx=7),
        monkeypatch,
        capsys,
    )
    append(
        transcript,
        {"type": "USER_INPUT", "step_index": 5},
        planner(6, ["grep_search"]),
        {"type": "GENERIC", "step_index": 7, "status": "DONE"},
        planner(8),
    )
    run("stop", base(transcript), monkeypatch, capsys)

    second_records = records(spooled()[-1])
    assert [
        (r["message.id"], r["tool_name"], r["call_id"], r.get("duration_ms"))
        for r in second_records
        if "call_id" in r
    ] == [(f"{CONVERSATION}:6", "grep_search", call_digest("call-3"), "80")]
    assert {
        r["message.id"]: r.get("duration_ms")
        for r in second_records
        if "call_id" not in r
    } == {
        f"{CONVERSATION}:6": "420",
        f"{CONVERSATION}:8": None,
    }
    assert state()["pending_tools"] == []


def test_flush_drops_stale_and_unmatched_indexed_tools_at_or_before_last_step(
    tmp_path, monkeypatch, capsys
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("stale", "Read"), stepIdx=0), monkeypatch, capsys)
    run(
        "pre-tool-use",
        base(**tool("unmatched", "Other"), stepIdx=2),
        monkeypatch,
        capsys,
    )
    transcript = write_transcript(
        tmp_path,
        [
            {"type": "USER_INPUT", "step_index": 0},
            planner(1, ["Read"]),
            {"type": "GENERIC", "step_index": 2, "status": "DONE"},
            planner(4),
        ],
    )
    run("post-invocation", base(transcript), monkeypatch, capsys)
    tool_decisions = [r for r in records(spooled()[0]) if "call_id" in r]
    # Stale stepIdx=0 never attaches to step 1 (step 1 gets synthetic id),
    # and both stepIdx=0 and unmatched stepIdx=2 are dropped (<= last step 4).
    assert [r["call_id"] for r in tool_decisions] == [call_digest("1:0")]
    assert state()["pending_tools"] == []


def test_latency_is_omitted_when_the_first_tool_step_is_ambiguous(
    tmp_path, monkeypatch, capsys, clock
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 750
    run("pre-tool-use", base(**tool("a", "Read")), monkeypatch, capsys)
    transcript = write_transcript(
        tmp_path, [planner(1, ["Read"]), planner(2, ["Read"])]
    )
    run("stop", base(transcript), monkeypatch, capsys)
    completions = [
        r for payload in spooled() for r in records(payload) if "call_id" not in r
    ]
    assert [r["message.id"] for r in completions] == [
        f"{CONVERSATION}:1",
        f"{CONVERSATION}:2",
    ]
    assert all("duration_ms" not in r for r in completions)


def test_unindexed_latency_not_attributed_across_invocations(
    tmp_path, monkeypatch, capsys, clock
):
    transcript = write_transcript(tmp_path, [])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 700
    run("pre-tool-use", base(**tool("inv1", "Read")), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert spooled() == []

    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 300
    run("pre-tool-use", base(**tool("inv2", "Read")), monkeypatch, capsys)
    append(transcript, planner(1, ["Read"]), planner(4, ["Read"]))
    run("stop", base(transcript), monkeypatch, capsys)
    completions = [
        r for payload in spooled() for r in records(payload) if "call_id" not in r
    ]
    assert [r["message.id"] for r in completions] == [
        f"{CONVERSATION}:1",
        f"{CONVERSATION}:4",
    ]
    assert all("duration_ms" not in r for r in completions)


def test_latency_without_step_idx_skips_leading_toolless_step(
    tmp_path, monkeypatch, capsys, clock
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 640
    run("pre-tool-use", base(**tool("a", "Read")), monkeypatch, capsys)
    transcript = write_transcript(
        tmp_path, [planner(1), planner(2, ["Read"]), planner(3)]
    )
    run("stop", base(transcript), monkeypatch, capsys)
    first, second, third = [
        r for payload in spooled() for r in records(payload) if "call_id" not in r
    ]
    assert "duration_ms" not in first
    assert second["message.id"] == f"{CONVERSATION}:2"
    assert second["duration_ms"] == "640"
    assert "duration_ms" not in third


@pytest.mark.parametrize("not_done_row", [False, True])
def test_stranded_indexed_tool_does_not_map_to_earlier_row_and_retries_identically(
    tmp_path, monkeypatch, capsys, clock, not_done_row
):
    initial_rows = [planner(1, ["Read"])]
    if not_done_row:
        initial_rows.extend(
            [
                planner(4, ["Read"], status="RUNNING"),
                {"type": "GENERIC", "step_index": 5, "status": "DONE"},
            ]
        )
    transcript = write_transcript(tmp_path, initial_rows)
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 100
    run("pre-tool-use", base(**tool("tool-4", "Read"), stepIdx=5), monkeypatch, capsys)
    clock["ms"] += 25
    run(
        "post-tool-use",
        base(**tool("tool-4", "Read"), stepIdx=5),
        monkeypatch,
        capsys,
    )

    with monkeypatch.context() as interrupted:
        write = agy_hooks._write_atomic

        def fail_state(path, value):
            if path.parent == agy_hooks.state_dir():
                raise TimeoutError
            write(path, value)

        interrupted.setattr(agy_hooks, "_write_atomic", fail_state)
        run("post-invocation", base(transcript), monkeypatch, capsys)

    new_rows = [planner(4, ["Read"])]
    if not not_done_row:
        new_rows.append({"type": "GENERIC", "step_index": 5, "status": "DONE"})
    append(transcript, *new_rows)
    run("stop", base(transcript), monkeypatch, capsys)

    # The retry includes step 4 even if both files have the same mtime.
    attempt1, attempt2 = sorted(map(records, spooled()), key=len)
    step1_a1 = [r for r in attempt1 if r["message.id"] == f"{CONVERSATION}:1"]
    step1_a2 = [r for r in attempt2 if r["message.id"] == f"{CONVERSATION}:1"]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step1_a1
    ] == [
        ("agy.tool_decision", call_digest("1:0"), None),
        ("agy.invocation_completed", None, None),
    ]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step1_a2
    ] == [
        ("agy.tool_decision", call_digest("1:0"), None),
        ("agy.invocation_completed", None, None),
    ]

    step4_a2 = [r for r in attempt2 if r["message.id"] == f"{CONVERSATION}:4"]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step4_a2
    ] == [
        ("agy.tool_decision", call_digest("tool-4"), "25"),
        ("agy.invocation_completed", None, "100"),
    ]
    assert state()["pending_tools"] == []
    assert state()["pending_invocation"] is None


def test_running_planner_keeps_its_tool_rows_readable(
    tmp_path, monkeypatch, capsys, clock
):
    # Planner 4 is still RUNNING when PostInvocation reads the whole file
    # (including its GENERIC 5); the cursor must not pass it.
    row1 = planner(1)
    transcript = write_transcript(
        tmp_path,
        [
            row1,
            planner(4, ["Edit"], status="RUNNING"),
            {"type": "GENERIC", "step_index": 5, "status": "DONE"},
        ],
    )
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 100
    run("pre-tool-use", base(**tool("edit", "Edit"), stepIdx=5), monkeypatch, capsys)
    clock["ms"] += 25
    run("post-tool-use", base(**tool("edit", "Edit"), stepIdx=5), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert state()["last_step_index"] == 1
    assert state()["byte_offset"] == len(json.dumps(row1)) + 1

    # The normal agent loop starts the next invocation before Stop reads the
    # DONE row. pending_invocation is a single slot, so this PreInvocation
    # replaces step 4's latency: the tool id and duration still pair, the
    # latency does not.
    run("pre-invocation", base(initialNumSteps=4), monkeypatch, capsys)
    append(transcript, planner(4, ["Edit"]))
    run("stop", base(transcript), monkeypatch, capsys)
    all_records = [r for payload in spooled() for r in records(payload)]
    step4 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:4"]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step4
    ] == [
        ("agy.tool_decision", call_digest("edit"), "25"),
        ("agy.invocation_completed", None, None),
    ]
    assert state()["pending_tools"] == []
    assert state()["pending_invocation"] is None


def test_abandoned_planner_does_not_strand_the_rows_after_it(
    tmp_path, monkeypatch, capsys
):
    # Planner 1 is cancelled and never becomes DONE. The transcript has moved
    # past it, so it must not hold the rows after it back: PostInvocation
    # flushes them instead of leaving everything to Stop, which reads one scan
    # window only.
    transcript = write_transcript(
        tmp_path,
        [
            planner(1, status="CANCELLED"),
            {"type": "GENERIC", "step_index": 2, "status": "DONE"},
        ]
        + [planner(step) for step in range(3, 153)],
    )
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)

    def completions():
        return [
            r["message.id"]
            for payload in spooled()
            for r in records(payload)
            if "call_id" not in r
        ]

    # One scan window each: PostInvocation must not leave its window to Stop.
    assert len(completions()) == agy_hooks.SCAN_MAX_STEPS

    run("stop", base(transcript), monkeypatch, capsys)
    assert sorted(completions()) == sorted(
        f"{CONVERSATION}:{step}" for step in range(3, 153)
    )


def test_error_planner_mid_turn_keeps_the_later_latencies(
    tmp_path, monkeypatch, capsys, clock
):
    # Planner 3 fails and never becomes DONE. It holds its own flush back, but
    # once the transcript moves past it the later invocations flush at
    # PostInvocation with their own latency instead of waiting for Stop.
    transcript = write_transcript(
        tmp_path,
        [planner(1, ["Read"]), {"type": "GENERIC", "step_index": 2, "status": "DONE"}],
    )
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 100
    run("pre-tool-use", base(**tool("read-1", "Read"), stepIdx=2), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)

    run("pre-invocation", base(initialNumSteps=2), monkeypatch, capsys)
    append(transcript, planner(3, ["Edit"], status="ERROR"))
    run("post-invocation", base(transcript), monkeypatch, capsys)

    run("pre-invocation", base(initialNumSteps=3), monkeypatch, capsys)
    clock["ms"] += 300
    run("pre-tool-use", base(**tool("edit-4", "Edit"), stepIdx=5), monkeypatch, capsys)
    append(
        transcript,
        planner(4, ["Edit"]),
        {"type": "GENERIC", "step_index": 5, "status": "DONE"},
    )
    run("post-invocation", base(transcript), monkeypatch, capsys)

    run("pre-invocation", base(initialNumSteps=5), monkeypatch, capsys)
    clock["ms"] += 400
    run("pre-tool-use", base(**tool("read-6", "Read"), stepIdx=7), monkeypatch, capsys)
    append(
        transcript,
        planner(6, ["Read"]),
        {"type": "GENERIC", "step_index": 7, "status": "DONE"},
    )
    run("stop", base(transcript), monkeypatch, capsys)

    assert {
        r["message.id"]: r.get("duration_ms")
        for payload in spooled()
        for r in records(payload)
        if "call_id" not in r
    } == {
        f"{CONVERSATION}:1": "100",
        f"{CONVERSATION}:4": "300",
        f"{CONVERSATION}:6": "400",
    }


def test_held_back_row_keeps_its_unindexed_tool(tmp_path, monkeypatch, capsys, clock):
    rows = [
        planner(1),
        {"type": "GENERIC", "step_index": 2, "status": "DONE"},
        planner(3, ["Edit"]),
        {"type": "GENERIC", "step_index": 4, "status": "DONE"},
    ]
    transcript = write_transcript(tmp_path, rows)
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("edit", "Edit")), monkeypatch, capsys)
    with monkeypatch.context() as limited:
        cutoff = sum(len(json.dumps(r)) + 1 for r in rows[:3])
        limited.setattr(agy_hooks, "SCAN_MAX_BYTES", cutoff)
        run("post-invocation", base(transcript), monkeypatch, capsys)
    run("stop", base(transcript), monkeypatch, capsys)

    assert [
        (r["message.id"], r.get("call_id"))
        for payload in spooled()
        for r in records(payload)
    ] == [
        (f"{CONVERSATION}:1", None),
        (f"{CONVERSATION}:3", call_digest("edit")),
        (f"{CONVERSATION}:3", None),
    ]


def test_row_cap_does_not_hold_back_a_row(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agy_hooks, "SCAN_MAX_STEPS", 2)
    transcript = write_transcript(tmp_path, [planner(step) for step in (1, 2, 3, 4)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert state()["last_step_index"] == 2
    run("stop", base(transcript), monkeypatch, capsys)
    assert state()["last_step_index"] == 4


def test_transcript_growth_after_fstat_still_holds_back(
    tmp_path, monkeypatch, capsys, clock
):
    rows = [
        planner(1, ["Read"]),
        {"type": "GENERIC", "step_index": 2, "status": "DONE"},
        planner(3, ["Edit"]),
        {"type": "GENERIC", "step_index": 4, "status": "DONE"},
    ]
    transcript = write_transcript(tmp_path, rows)
    cutoff = sum(len(json.dumps(r)) + 1 for r in rows[:3])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("t1", "Read"), stepIdx=2), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("t3", "Edit"), stepIdx=4), monkeypatch, capsys)
    real_fstat = os.fstat

    def before_growth(fd):  # GENERIC 4 lands after the size was sampled.
        info = real_fstat(fd)
        return type("Stat", (), {"st_ino": info.st_ino, "st_size": cutoff})

    with monkeypatch.context() as limited:
        limited.setattr(agy_hooks, "SCAN_MAX_BYTES", cutoff)
        limited.setattr(agy_hooks.os, "fstat", before_growth)
        run("post-invocation", base(transcript), monkeypatch, capsys)
    assert state()["last_step_index"] == 1

    run("stop", base(transcript), monkeypatch, capsys)
    all_records = [r for payload in spooled() for r in records(payload)]
    assert [
        (r["message.id"], r.get("call_id"))
        for r in all_records
        if r["event.name"] == "agy.tool_decision"
    ] == [
        (f"{CONVERSATION}:1", call_digest("t1")),
        (f"{CONVERSATION}:3", call_digest("t3")),
    ]


def test_partial_spool_failure_preserves_latency_for_redelivery(
    tmp_path, monkeypatch, capsys, clock
):
    monkeypatch.setattr(agy_hooks, "OTLP_MAX_RECORDS", 2)
    transcript = write_transcript(
        tmp_path,
        [
            planner(1),
            planner(2),
            planner(3),
            planner(7, ["Read"]),
            {"type": "GENERIC", "step_index": 8, "status": "DONE"},
        ],
    )
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 900
    run("pre-tool-use", base(**tool("tool-7", "Read"), stepIdx=8), monkeypatch, capsys)

    real_spool = agy_hooks._spool
    calls = 0

    def fail_after_first(directory, text, limit, *, bound):
        nonlocal calls
        calls += 1
        if calls > 1:
            return False
        return real_spool(directory, text, limit, bound=bound)

    with monkeypatch.context() as partial:
        partial.setattr(agy_hooks, "_spool", fail_after_first)
        run("post-invocation", base(transcript), monkeypatch, capsys)

    assert state()["last_step_index"] == 2
    assert state()["pending_invocation"] is not None

    run("stop", base(transcript), monkeypatch, capsys)
    all_records = [r for payload in spooled() for r in records(payload)]
    step7 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:7"]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step7
    ] == [
        ("agy.tool_decision", call_digest("tool-7"), None),
        ("agy.invocation_completed", None, "900"),
    ]
    assert state()["pending_invocation"] is None
    assert state()["pending_tools"] == []


def test_scan_truncation_preserves_indexed_tool_and_latency(
    tmp_path, monkeypatch, capsys, clock
):
    # SCAN_MAX_STEPS=1 stops at planner 3, after planner 1's GENERIC 2.
    row1 = planner(1, ["Read"])
    gen2 = {"type": "GENERIC", "step_index": 2, "status": "DONE"}
    transcript = write_transcript(tmp_path, [row1, gen2, planner(3)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 500
    run("pre-tool-use", base(**tool("read-1", "Read"), stepIdx=2), monkeypatch, capsys)
    clock["ms"] += 40
    run("post-tool-use", base(**tool("read-1", "Read"), stepIdx=2), monkeypatch, capsys)

    with monkeypatch.context() as limited:
        limited.setattr(agy_hooks, "SCAN_MAX_STEPS", 1)
        run("post-invocation", base(transcript), monkeypatch, capsys)

    (payload,) = spooled()
    assert [
        (r["event.name"], r["message.id"], r.get("call_id"), r.get("duration_ms"))
        for r in records(payload)
    ] == [
        ("agy.tool_decision", f"{CONVERSATION}:1", call_digest("read-1"), "40"),
        ("agy.invocation_completed", f"{CONVERSATION}:1", None, "500"),
    ]
    assert state()["last_step_index"] == 1
    assert state()["byte_offset"] == sum(len(json.dumps(r)) + 1 for r in (row1, gen2))

    run("stop", base(transcript), monkeypatch, capsys)
    completions = [
        r["message.id"]
        for payload in spooled()
        for r in records(payload)
        if r["event.name"] == "agy.invocation_completed"
    ]
    assert completions == [f"{CONVERSATION}:1", f"{CONVERSATION}:3"]
    assert state()["pending_tools"] == []
    assert state()["pending_invocation"] is None


def test_scan_byte_truncation_holds_back_final_planner_row(
    tmp_path, monkeypatch, capsys, clock
):
    row1 = planner(1, ["Read"])
    gen2 = {"type": "GENERIC", "step_index": 2, "status": "DONE"}
    row3 = planner(3, ["Edit"])
    gen4 = {"type": "GENERIC", "step_index": 4, "status": "DONE"}
    transcript = write_transcript(tmp_path, [row1, gen2, row3, gen4])
    # Budget ends right after row3, before gen4 can be read.
    cutoff = sum(len(json.dumps(r)) + 1 for r in (row1, gen2, row3))

    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 300
    run("pre-tool-use", base(**tool("t1", "Read"), stepIdx=2), monkeypatch, capsys)
    clock["ms"] += 20
    run("post-tool-use", base(**tool("t1", "Read"), stepIdx=2), monkeypatch, capsys)

    run("pre-invocation", base(initialNumSteps=3), monkeypatch, capsys)
    clock["ms"] += 600
    run("pre-tool-use", base(**tool("t3", "Edit"), stepIdx=4), monkeypatch, capsys)
    clock["ms"] += 45
    run("post-tool-use", base(**tool("t3", "Edit"), stepIdx=4), monkeypatch, capsys)

    with monkeypatch.context() as limited:
        limited.setattr(agy_hooks, "SCAN_MAX_BYTES", cutoff)
        run("post-invocation", base(transcript), monkeypatch, capsys)

    # Row 1 flushed; row 3 held back because scan was truncated before gen4.
    assert state()["last_step_index"] == 1
    assert state()["pending_invocation"] is not None
    assert len(state()["pending_tools"]) == 1

    run("stop", base(transcript), monkeypatch, capsys)
    all_records = [r for payload in spooled() for r in records(payload)]
    step1 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:1"]
    step3 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:3"]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step1
    ] == [
        ("agy.tool_decision", call_digest("t1"), "20"),
        ("agy.invocation_completed", None, None),
    ]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step3
    ] == [
        ("agy.tool_decision", call_digest("t3"), "45"),
        ("agy.invocation_completed", None, "600"),
    ]
    assert state()["last_step_index"] == 3
    assert state()["pending_tools"] == []
    assert state()["pending_invocation"] is None


def test_final_stop_does_not_hold_back_final_planner_row(
    tmp_path, monkeypatch, capsys, clock
):
    # Reviewer r4 Finding 1 repro: Stop (final=True) with a truncated scan must
    # flush all scanned planner rows rather than holding back the last row.
    row1 = planner(1, ["Read"])
    gen2 = {"type": "GENERIC", "step_index": 2, "status": "DONE"}
    row3 = planner(3, ["Edit"])
    gen4 = {"type": "GENERIC", "step_index": 4, "status": "DONE"}
    row5 = planner(5)
    transcript = write_transcript(tmp_path, [row1, gen2, row3, gen4, row5])

    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 300
    run("pre-tool-use", base(**tool("t1", "Read"), stepIdx=2), monkeypatch, capsys)
    clock["ms"] += 20
    run("post-tool-use", base(**tool("t1", "Read"), stepIdx=2), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("t3", "Edit"), stepIdx=4), monkeypatch, capsys)
    clock["ms"] += 45
    run("post-tool-use", base(**tool("t3", "Edit"), stepIdx=4), monkeypatch, capsys)

    with monkeypatch.context() as limited:
        limited.setattr(agy_hooks, "SCAN_MAX_STEPS", 2)
        run("stop", base(transcript), monkeypatch, capsys)

    completions = [
        r["message.id"]
        for payload in spooled()
        for r in records(payload)
        if r["event.name"] == "agy.invocation_completed"
    ]
    assert completions == [f"{CONVERSATION}:1", f"{CONVERSATION}:3"]
    assert state()["last_step_index"] == 3
    assert state()["pending_tools"] == []
    assert state()["byte_offset"] == sum(
        len(json.dumps(r)) + 1 for r in (row1, gen2, row3, gen4)
    )

    # A subsequent flush picks up the remaining row beyond SCAN_MAX_STEPS.
    run("stop", base(transcript), monkeypatch, capsys)
    completions = sorted(
        r["message.id"]
        for payload in spooled()
        for r in records(payload)
        if r["event.name"] == "agy.invocation_completed"
    )
    assert completions == [
        f"{CONVERSATION}:1",
        f"{CONVERSATION}:3",
        f"{CONVERSATION}:5",
    ]
    assert state()["last_step_index"] == 5


def test_final_stop_byte_truncation_flushes_row_with_synthetic_tool_id(
    tmp_path, monkeypatch, capsys, clock
):
    row1 = planner(1, ["Read"])
    gen2 = {"type": "GENERIC", "step_index": 2, "status": "DONE"}
    row3 = planner(3, ["Edit"])
    gen4 = {"type": "GENERIC", "step_index": 4, "status": "DONE"}
    transcript = write_transcript(tmp_path, [row1, gen2, row3, gen4])
    cutoff = sum(len(json.dumps(r)) + 1 for r in (row1, gen2, row3))

    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 200
    run("pre-tool-use", base(**tool("t1", "Read"), stepIdx=2), monkeypatch, capsys)
    clock["ms"] += 20
    run("post-tool-use", base(**tool("t1", "Read"), stepIdx=2), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("t3", "Edit"), stepIdx=4), monkeypatch, capsys)
    clock["ms"] += 45
    run("post-tool-use", base(**tool("t3", "Edit"), stepIdx=4), monkeypatch, capsys)

    with monkeypatch.context() as limited:
        limited.setattr(agy_hooks, "SCAN_MAX_BYTES", cutoff)
        run("stop", base(transcript), monkeypatch, capsys)

    all_records = [r for payload in spooled() for r in records(payload)]
    step1 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:1"]
    step3 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:3"]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step1
    ] == [
        ("agy.tool_decision", call_digest("t1"), "20"),
        ("agy.invocation_completed", None, "200"),
    ]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step3
    ] == [
        ("agy.tool_decision", call_digest("3:0"), None),
        ("agy.invocation_completed", None, None),
    ]
    assert state()["last_step_index"] == 3


def test_unindexed_latency_omitted_when_only_older_invocation_row_is_visible(
    tmp_path, monkeypatch, capsys, clock
):
    transcript = write_transcript(tmp_path, [])
    run("pre-invocation", base(initialNumSteps=1), monkeypatch, capsys)
    clock["ms"] += 700
    run("pre-tool-use", base(**tool("inv1", "Read")), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert spooled() == []

    # Invocation 2 starts at step 4 and runs a tool at +300 ms, but only
    # invocation 1's planner row (step 1) is on disk when Stop runs.
    run("pre-invocation", base(initialNumSteps=4), monkeypatch, capsys)
    clock["ms"] += 300
    run("pre-tool-use", base(**tool("inv2", "Edit")), monkeypatch, capsys)
    append(transcript, planner(1, ["Read"]))
    run("stop", base(transcript), monkeypatch, capsys)

    completions = [
        r for payload in spooled() for r in records(payload) if "call_id" not in r
    ]
    assert [r["message.id"] for r in completions] == [f"{CONVERSATION}:1"]
    assert "duration_ms" not in completions[0]


def test_two_invocations_indexed_tools_flushed_together_on_stop(
    tmp_path, monkeypatch, capsys, clock
):
    transcript = write_transcript(tmp_path, [])
    run("pre-invocation", base(initialNumSteps=1), monkeypatch, capsys)
    clock["ms"] += 700
    run("pre-tool-use", base(**tool("inv1", "Read"), stepIdx=2), monkeypatch, capsys)
    clock["ms"] += 30
    run("post-tool-use", base(**tool("inv1", "Read"), stepIdx=2), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert spooled() == []

    run("pre-invocation", base(initialNumSteps=4), monkeypatch, capsys)
    clock["ms"] += 350
    run("pre-tool-use", base(**tool("inv2", "Edit"), stepIdx=5), monkeypatch, capsys)
    clock["ms"] += 55
    run("post-tool-use", base(**tool("inv2", "Edit"), stepIdx=5), monkeypatch, capsys)
    append(
        transcript,
        {"type": "USER_INPUT", "step_index": 0},
        planner(1, ["Read"]),
        {"type": "GENERIC", "step_index": 2, "status": "DONE"},
        planner(4, ["Edit"]),
        {"type": "GENERIC", "step_index": 5, "status": "DONE"},
    )
    run("stop", base(transcript), monkeypatch, capsys)

    all_records = [r for payload in spooled() for r in records(payload)]
    step1 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:1"]
    step4 = [r for r in all_records if r["message.id"] == f"{CONVERSATION}:4"]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step1
    ] == [
        ("agy.tool_decision", call_digest("inv1"), "30"),
        ("agy.invocation_completed", None, None),
    ]
    assert [
        (r["event.name"], r.get("call_id"), r.get("duration_ms")) for r in step4
    ] == [
        ("agy.tool_decision", call_digest("inv2"), "55"),
        ("agy.invocation_completed", None, "350"),
    ]
    assert state()["pending_tools"] == []
    assert state()["pending_invocation"] is None


def test_exact_match_step_idx_with_max_seen_guard(tmp_path, monkeypatch, capsys, clock):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 250
    run("pre-tool-use", base(**tool("exact", "Read"), stepIdx=1), monkeypatch, capsys)
    clock["ms"] += 15
    run("post-tool-use", base(**tool("exact", "Read"), stepIdx=1), monkeypatch, capsys)
    transcript = write_transcript(tmp_path, [planner(1, ["Read"])])
    run("stop", base(transcript), monkeypatch, capsys)

    all_records = [r for payload in spooled() for r in records(payload)]
    assert [
        (r["event.name"], r["message.id"], r.get("call_id"), r.get("duration_ms"))
        for r in all_records
    ] == [
        ("agy.tool_decision", f"{CONVERSATION}:1", call_digest("exact"), "15"),
        ("agy.invocation_completed", f"{CONVERSATION}:1", None, "250"),
    ]
    assert state()["pending_tools"] == []
    assert state()["pending_invocation"] is None


@pytest.mark.parametrize(
    ("first_step_idx", "expected_step"),
    [
        (2, 1),  # Tool step 2 follows PLANNER_RESPONSE step 1.
        (5, 4),  # Tool step 5 follows PLANNER_RESPONSE step 4.
        (0, None),  # Stale tool step before any flushed PLANNER_RESPONSE.
    ],
)
def test_latency_maps_tool_step_idx_to_preceding_planner_step(
    tmp_path, monkeypatch, capsys, clock, first_step_idx, expected_step
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    clock["ms"] += 900
    run(
        "pre-tool-use",
        base(**tool("a", "run_command"), stepIdx=first_step_idx),
        monkeypatch,
        capsys,
    )
    run(
        "pre-tool-use",
        base(**tool("b", "read_file"), stepIdx=first_step_idx + 1),
        monkeypatch,
        capsys,
    )
    transcript = write_transcript(
        tmp_path,
        [
            {"type": "USER_INPUT", "step_index": 0},
            planner(1, ["run_command", "read_file"]),
            {"type": "GENERIC", "step_index": 2, "status": "DONE"},
            {"type": "GENERIC", "step_index": 3, "status": "DONE"},
            planner(4, ["run_command"]),
            {"type": "GENERIC", "step_index": 5, "status": "DONE"},
            planner(6),
        ],
    )
    run("stop", base(transcript), monkeypatch, capsys)
    completions = {
        r["message.id"]: r.get("duration_ms")
        for payload in spooled()
        for r in records(payload)
        if "call_id" not in r
    }
    assert completions == {
        f"{CONVERSATION}:1": "900" if expected_step == 1 else None,
        f"{CONVERSATION}:4": "900" if expected_step == 4 else None,
        f"{CONVERSATION}:6": None,
    }


def test_post_tool_use_without_pre_still_reports_the_tool(
    tmp_path, monkeypatch, capsys, clock
):
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("post-tool-use", base(**tool("t9", "run_command")), monkeypatch, capsys)
    transcript = write_transcript(tmp_path, [planner(1, ["run_command"])])
    run("post-invocation", base(transcript), monkeypatch, capsys)
    decision, _ = records(spooled()[0])
    assert decision["call_id"] == call_digest("t9") and "duration_ms" not in decision


def test_scan_is_incremental_and_recovers_from_a_rewritten_file(
    tmp_path, monkeypatch, capsys, clock
):
    transcript = write_transcript(tmp_path, [planner(1), planner(2)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert state()["byte_offset"] == transcript.stat().st_size
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert len(spooled()) == 1

    transcript.write_text(json.dumps(planner(3)) + "\n")  # Shrank.
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert len(spooled()) == 2

    # The offset now lands inside a line: read again from the start.
    filler = {"type": "USER_INPUT", "content": "x" * 400}
    rows = [filler, planner(3), planner(4)]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
    run("post-invocation", base(transcript), monkeypatch, capsys)
    steps = [r["message.id"] for p in spooled() for r in records(p)]
    assert sorted(steps) == [f"{CONVERSATION}:{n}" for n in (1, 2, 3, 4)]


def test_only_allowlisted_metadata_is_stored_or_spooled(
    tmp_path, monkeypatch, capsys, clock
):
    cwd = tmp_path / "orchard"
    cwd.mkdir()
    rows = [
        {"type": "USER_INPUT", "step_index": 0, "content": SECRET},
        planner(1, ["run_command"], error=SECRET, extra_field=SECRET),
    ]
    transcript = write_transcript(tmp_path, rows[:1])
    common = base(
        transcript,
        initialNumSteps=1,
        cwd=str(cwd),
        workspacePaths=[str(cwd)],
        error=SECRET,
        terminationReason=SECRET,
    )
    run("session-start", common, monkeypatch, capsys)
    run("pre-invocation", common, monkeypatch, capsys)
    raw_id = f"/private/{SECRET}"
    run("pre-tool-use", {**common, **tool(raw_id, "run_command")}, monkeypatch, capsys)
    run("post-tool-use", {**common, **tool(raw_id, "run_command")}, monkeypatch, capsys)
    assert state()["pending_tools"][0]["call_id"] == call_digest(raw_id)
    assert raw_id not in json.dumps(state())
    append(transcript, rows[1])
    written = [p for p in (tmp_path / ".tokenage").rglob("*") if p.is_file()]
    run("post-invocation", common, monkeypatch, capsys)
    run("stop", common, monkeypatch, capsys)
    written += [p for p in (tmp_path / ".tokenage").rglob("*") if p.is_file()]
    assert len(spooled()) == 1 and len(written) > 4
    for path in written:
        if path.exists():
            text = path.read_text()
            # No path: the transcript's directory and file name stay out.
            assert SECRET not in text and "transcript_full" not in text
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    allowed = {
        "event.name",
        "session.id",
        "message.id",
        "call_id",
        "tool_name",
        "duration_ms",
        "model",
        "provider",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
        "http.response.status_code",
        "_time",
    }
    assert {key for record in records(spooled()[0]) for key in record} == allowed
    assert set(state()) == {
        "binding",
        "resync",
        "last_step_index",
        "byte_offset",
        "discarding_line",
        "transcript_inode",
        "pending_invocation",
        "pending_tools",
    }
    assert stat.S_IMODE(agy_hooks.state_dir().stat().st_mode) == 0o700
    assert stat.S_IMODE(agy_hooks.otlp_dir().stat().st_mode) == 0o700


def test_state_files_are_pruned_by_age_and_count(monkeypatch, capsys):
    monkeypatch.setattr(agy_hooks, "STATE_MAX_FILES", 2)
    for name in ("c1", "c2", "c3"):
        run("pre-invocation", {"conversationId": name}, monkeypatch, capsys)
    assert len(list(agy_hooks.state_dir().glob("*.json"))) == 2
    old = next(agy_hooks.state_dir().glob("*.json"))
    os.utime(old, (0, 0))
    run("pre-invocation", {"conversationId": "c4"}, monkeypatch, capsys)
    assert not old.exists()


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("busy", [False, True])
def test_pruning_skips_busy_or_refreshed_checkpoints(monkeypatch, expired, busy):
    directory = agy_hooks.state_dir()
    directory.mkdir(parents=True)
    checkpoint = directory / "held.json"
    checkpoint.write_text("{}")
    if expired:
        os.utime(checkpoint, (0, 0))
    monkeypatch.setattr(agy_hooks, "STATE_MAX_FILES", 0)

    held = agy_hooks._lock(directory / "held.lock")
    if not busy:
        os.close(held)
        real_flock = fcntl.flock

        def refresh(fd, operation):
            # Simulate a hook rewriting the state before the pruner locks it.
            os.utime(checkpoint, ns=(1, checkpoint.stat().st_mtime_ns + 1))
            real_flock(fd, operation)

        monkeypatch.setattr(fcntl, "flock", refresh)
    try:
        agy_hooks._prune(directory)
        assert checkpoint.exists()
    finally:
        if busy:
            os.close(held)


def test_pruning_never_removes_a_lock_a_hook_holds(monkeypatch, capsys):
    directory = agy_hooks.state_dir()
    directory.mkdir(parents=True)
    for name in ("held.lock", "idle.lock", "stale.lock", "stale.json", "note.txt"):
        (directory / name).write_text("{}")
        os.utime(directory / name, (0, 0))
    held = os.open(directory / "held.lock", os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)  # Another hook, mid-update, no state yet.
    try:
        run("pre-invocation", {"conversationId": "c1"}, monkeypatch, capsys)
        digest = hashlib.sha256(b"c1").hexdigest()
        assert sorted(p.name for p in directory.iterdir()) == sorted(
            ["held.lock", "note.txt", f"{digest}.json", f"{digest}.lock"]
        )
        # The lock on the path is still the one that hook holds.
        assert os.fstat(held).st_ino == (directory / "held.lock").stat().st_ino
    finally:
        os.close(held)


def test_a_hook_waiting_on_a_pruned_lock_takes_the_new_one(monkeypatch):
    directory = agy_hooks.state_dir()
    directory.mkdir(parents=True)
    path = directory / "x.lock"
    real = fcntl.flock
    calls = []

    def flock(fd, operation):
        if not calls:  # Pruned between this hook's open and its lock.
            path.unlink()
            path.write_text("")
        calls.append(fd)
        return real(fd, operation)

    monkeypatch.setattr(agy_hooks.fcntl, "flock", flock)
    fd = agy_hooks._lock(path)
    try:
        assert len(calls) == 2
        assert os.fstat(fd).st_ino == path.stat().st_ino
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    "event", ["session-start", "pre-tool-use", "post-invocation", "stop"]
)
def test_each_hook_reads_the_login_once(tmp_path, monkeypatch, capsys, event):
    """A second read could belong to another login than the first."""
    real, calls = agy_hooks.binding, []
    monkeypatch.setattr(agy_hooks, "binding", lambda: calls.append(1) or real())
    transcript = write_transcript(tmp_path, [planner(1)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    calls.clear()
    run(event, base(transcript, cwd=str(tmp_path)), monkeypatch, capsys)
    assert len(calls) == 1
    if event != "pre-tool-use":
        directory = (
            agy_hooks.event_dir() if event == "session-start" else agy_hooks.otlp_dir()
        )
        (path,) = directory.glob("*.json")
        assert path.name.split(".")[-2] == real()


def test_a_new_login_never_receives_the_previous_logins_usage(
    tmp_path, monkeypatch, capsys, clock
):
    transcript = write_transcript(tmp_path, [])
    first = agy_hooks.binding()
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("a1", "run_command")), monkeypatch, capsys)
    append(transcript, planner(1, ["run_command"]))  # Never flushed as A.
    assert state()["binding"] == first

    second = sign_in()  # logout --keep-agents, then another account.
    run("pre-invocation", base(initialNumSteps=2), monkeypatch, capsys)
    after = state()
    assert after["binding"] == second and after["pending_tools"] == []
    assert after["last_step_index"] == 1 and after["resync"] is False
    append(transcript, planner(3, ["run_command"]))
    run("stop", base(transcript), monkeypatch, capsys)

    (path,) = agy_hooks.otlp_dir().glob("*.json")
    assert path.name.split(".")[-2] == second
    got = records(json.loads(path.read_text()))
    assert {r["message.id"] for r in got} == {f"{CONVERSATION}:3"}
    assert call_digest("a1") not in {r.get("call_id") for r in got}


def test_a_login_change_mid_invocation_skips_to_the_transcript_end(
    tmp_path, monkeypatch, capsys, clock
):
    transcript = write_transcript(tmp_path, [planner(1)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("a1", "run_command")), monkeypatch, capsys)

    second = sign_in()
    run("post-tool-use", base(**tool("a1", "run_command")), monkeypatch, capsys)
    assert state()["resync"] is True and state()["pending_invocation"] is None
    run("post-invocation", base(transcript), monkeypatch, capsys)
    append(transcript, planner(2))  # Written late, still the old invocation.
    run("stop", base(transcript), monkeypatch, capsys)
    after = state()
    assert spooled() == [] and after["pending_tools"] == []
    assert after["last_step_index"] == 2 and after["resync"] is True
    assert after["byte_offset"] == transcript.stat().st_size

    run("pre-invocation", base(transcript, initialNumSteps=3), monkeypatch, capsys)
    append(transcript, planner(3))
    run("stop", base(transcript), monkeypatch, capsys)
    (path,) = agy_hooks.otlp_dir().glob("*.json")
    assert path.name.split(".")[-2] == second
    (completed,) = records(json.loads(path.read_text()))
    assert completed["message.id"] == f"{CONVERSATION}:3"


def test_usage_from_signed_out_time_is_never_sent_after_signing_in(
    tmp_path, monkeypatch, capsys, clock
):
    from client.auth import clear_credentials

    transcript = write_transcript(tmp_path, [planner(1)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    clear_credentials()
    run("pre-tool-use", base(**tool("a1", "run_command")), monkeypatch, capsys)
    append(transcript, planner(2, ["run_command"]))
    run("post-invocation", base(transcript), monkeypatch, capsys)
    assert state()["last_step_index"] == 2 and state()["pending_tools"] == []
    append(transcript, planner(3))  # Signed out, and no hook saw it.

    sign_in()
    run("stop", base(transcript), monkeypatch, capsys)
    assert state()["last_step_index"] == 3
    steps = [r["message.id"] for p in spooled() for r in records(p)]
    assert steps == [f"{CONVERSATION}:1"]  # Sent while signed in, before.


def test_tool_call_without_an_id_is_paired_by_step_and_name(
    tmp_path, monkeypatch, capsys, clock
):
    def call(name, **extra):
        return base(toolCall={"name": name, "args": {"cmd": SECRET}}, **extra)

    run("pre-tool-use", call("run_command", stepIdx=4), monkeypatch, capsys)
    clock["ms"] += 250
    run("post-tool-use", call("run_command", stepIdx=4), monkeypatch, capsys)
    run("pre-tool-use", call("view_file"), monkeypatch, capsys)  # Nothing to key on.
    run("pre-tool-use", call("view_file", stepIdx=True), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("real", "grep_search")), monkeypatch, capsys)
    assert [(t["call_id"], t["duration_ms"]) for t in state()["pending_tools"]] == [
        (call_digest("step:4:run_command"), 250),
        (call_digest("real"), None),
    ]


def test_pending_tools_stay_bounded_without_a_flush(monkeypatch, capsys, clock):
    monkeypatch.setattr(agy_hooks, "PENDING_TOOLS_MAX", 3)
    for number in range(5):
        run("pre-tool-use", base(**tool(f"t{number}", "x")), monkeypatch, capsys)
    clock["ms"] += 40
    run("post-tool-use", base(**tool("t0", "x")), monkeypatch, capsys)  # Evicted.
    run("post-tool-use", base(**tool("t4", "x")), monkeypatch, capsys)
    after = state()
    assert "tool_starts" not in after
    assert [(t["call_id"], t["duration_ms"]) for t in after["pending_tools"]] == [
        (call_digest("t3"), None),
        (call_digest("t4"), 40),
        (call_digest("t0"), None),
    ]


def test_a_full_spool_does_not_move_the_cursor_past_unsent_steps(
    tmp_path, monkeypatch, capsys, clock
):
    monkeypatch.setattr(agy_hooks, "OTLP_MAX_RECORDS", 2)
    transcript = write_transcript(tmp_path, [planner(1), planner(2, ["run_command"])])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("pre-tool-use", base(**tool("t1", "run_command")), monkeypatch, capsys)

    monkeypatch.setattr(agy_hooks, "OTLP_MAX_FILES", 0)
    run("stop", base(transcript), monkeypatch, capsys)
    after = state()
    assert spooled() == [] and after["last_step_index"] == -1
    assert after["byte_offset"] == 0 and len(after["pending_tools"]) == 1

    monkeypatch.setattr(agy_hooks, "OTLP_MAX_FILES", 1)  # Room for step 1 only.
    run("stop", base(transcript), monkeypatch, capsys)
    after = state()
    assert [r["message.id"] for p in spooled() for r in records(p)] == [
        f"{CONVERSATION}:1"
    ]
    assert after["last_step_index"] == 1 and after["byte_offset"] == 0
    assert [t["call_id"] for t in after["pending_tools"]] == [call_digest("t1")]

    otlp_spool.clear_spool()  # Delivered: a later hook picks up where it stopped.
    monkeypatch.setattr(agy_hooks, "OTLP_MAX_FILES", 10)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    got = [(r["message.id"], r.get("call_id")) for p in spooled() for r in records(p)]
    assert sorted(got, key=str) == [
        (f"{CONVERSATION}:2", call_digest("t1")),
        (f"{CONVERSATION}:2", None),
    ]
    after = state()
    assert after["last_step_index"] == 2 and after["pending_tools"] == []
    assert after["byte_offset"] == transcript.stat().st_size


@pytest.mark.parametrize("conversation", [CONVERSATION, "c" * 200])
def test_large_steps_keep_their_completion_and_capped_tools_in_one_file(
    tmp_path, monkeypatch, capsys, clock, conversation
):
    names = [f"tool_{number:03}_" + "n" * 119 for number in range(250)]
    transcript = write_transcript(tmp_path, [planner(1, names), planner(2, names)])
    run(
        "pre-invocation",
        base(conversationId=conversation, initialNumSteps=0),
        monkeypatch,
        capsys,
    )
    run(
        "pre-tool-use",
        base(conversationId=conversation, **tool("overflow", names[-1])),
        monkeypatch,
        capsys,
    )
    run("stop", base(transcript, conversationId=conversation), monkeypatch, capsys)

    paths = list(agy_hooks.otlp_dir().glob("*.json"))
    assert len(paths) == 2
    messages = set()
    for path in paths:
        assert path.stat().st_size <= agy_hooks.OTLP_MAX_BYTES
        *decisions, completion = records(json.loads(path.read_text()))
        assert 0 < len(decisions) <= agy_hooks.AGY_MAX_BUFFERED_TOOLS
        if conversation == CONVERSATION:
            assert len(decisions) == 100
        assert [r["tool_name"] for r in decisions] == names[: len(decisions)]
        assert all(r["event.name"] == "agy.tool_decision" for r in decisions)
        assert call_digest("overflow", conversation) not in {
            r["call_id"] for r in decisions
        }
        assert completion["event.name"] == "agy.invocation_completed"
        assert {r["message.id"] for r in decisions} == {completion["message.id"]}
        messages.add(completion["message.id"])
    assert messages == {f"{conversation}:1", f"{conversation}:2"}
    assert state()["last_step_index"] == 2


def test_a_replaced_transcript_with_an_unread_step_before_the_offset(
    tmp_path, monkeypatch, capsys, clock
):
    unread = json.dumps(planner(2)) + "\n"
    empty = json.dumps({"type": "USER_INPUT", "content": ""}) + "\n"
    filler = {"type": "USER_INPUT", "content": "x" * (len(unread) - len(empty))}
    transcript = write_transcript(tmp_path, [planner(1), filler])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    before = state()
    assert before["byte_offset"] == transcript.stat().st_size

    # Same size, and the old offset still falls just after a newline.
    replacement = transcript.with_name("replacement.jsonl")
    replacement.write_text(json.dumps(planner(1)) + "\n" + unread)
    assert replacement.stat().st_size == before["byte_offset"]
    os.replace(replacement, transcript)
    assert transcript.stat().st_ino != before["transcript_inode"]
    run("post-invocation", base(transcript), monkeypatch, capsys)
    steps = [r["message.id"] for p in spooled() for r in records(p)]
    assert sorted(steps) == [f"{CONVERSATION}:1", f"{CONVERSATION}:2"]
    assert state()["transcript_inode"] == transcript.stat().st_ino


# ------------------------------------------------------------ OTLP spool


def spool_one(tmp_path, monkeypatch, capsys):
    transcript = write_transcript(tmp_path, [planner(1)])
    run("pre-invocation", base(initialNumSteps=0), monkeypatch, capsys)
    run("post-invocation", base(transcript), monkeypatch, capsys)
    (path,) = otlp_spool.spool_dir().glob("*.json")
    return path


@pytest.mark.parametrize(
    "status,retained",
    [
        (200, False),
        (204, False),
        (400, False),
        (401, True),
        (403, True),
        (404, False),
        (408, True),
        (422, False),
        (429, True),
        (500, True),
        (503, True),
        (0, True),
    ],
)
def test_drain_delivery(tmp_path, monkeypatch, capsys, status, retained):
    path = spool_one(tmp_path, monkeypatch, capsys)
    body = path.read_bytes()

    def post(self, url, **kwargs):
        assert url == "https://collector.example/otlp/v1/logs"
        assert kwargs["headers"]["x-tokenage-token"] == "fake-ingest"
        assert kwargs["content"] == body
        if not status:
            raise httpx.ConnectError("offline")
        return httpx.Response(status)

    monkeypatch.setattr(httpx.Client, "post", post)
    assert otlp_spool.drain_once() is not retained
    assert path.exists() is retained


def test_drain_uses_one_snapshot_of_the_credentials(tmp_path, monkeypatch, capsys):
    """The login changes while the drain starts: the files it picks, the token
    and the endpoint must still all belong to the same login."""
    old = {"server_url": "https://collector.example", "ingest_token": "fake-ingest"}
    mine = spool_one(tmp_path, monkeypatch, capsys)
    body = mine.read_bytes()
    sign_in()
    assert spool('{"resourceLogs":[],"other":1}')
    reads = []
    # The drain read the credentials just before the other account signed in.
    monkeypatch.setattr(
        otlp_spool, "load_credentials", lambda: reads.append(1) or dict(old)
    )
    monkeypatch.setattr(
        agy_hooks, "binding", lambda: pytest.fail("a second credentials read")
    )
    posted = []

    def post(self, url, **kwargs):
        posted.append((url, kwargs["headers"]["x-tokenage-token"], kwargs["content"]))
        return httpx.Response(200)

    monkeypatch.setattr(httpx.Client, "post", post)
    assert otlp_spool.drain_once()
    assert posted == [("https://collector.example/otlp/v1/logs", "fake-ingest", body)]
    assert reads == [1]
    (other,) = otlp_spool.spool_dir().glob("*.json")
    assert other.read_bytes() == b'{"resourceLogs":[],"other":1}'

    monkeypatch.setattr(
        otlp_spool, "load_credentials", lambda: (_ for _ in ()).throw(ValueError())
    )
    assert otlp_spool.drain_once()  # Unreadable credentials: nothing is sent.
    assert len(posted) == 1


def test_spooled_usage_survives_a_long_weekend(tmp_path, monkeypatch, capsys):
    path = spool_one(tmp_path, monkeypatch, capsys)
    age = path.stat().st_mtime - 6 * 86400
    os.utime(path, (age, age))
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: httpx.Response(503))
    assert otlp_spool.drain_once() is False and path.exists()
    assert otlp_spool.RETENTION_SECONDS == 7 * 86400
    age -= 2 * 86400
    os.utime(path, (age, age))
    assert otlp_spool.drain_once() and not path.exists()


def test_drain_posts_to_the_recorded_collector_oldest_first(
    tmp_path, monkeypatch, capsys
):
    from client.auth import remember_collector

    remember_collector("https://ingest.example/otlp/v1/logs")
    first = spool_one(tmp_path, monkeypatch, capsys)
    os.utime(first, (first.stat().st_mtime - 50, first.stat().st_mtime - 50))
    assert spool()
    posted = []
    clients = []

    def post(self, url, **kwargs):
        clients.append(self)
        posted.append((url, kwargs["content"]))
        return httpx.Response(500 if len(posted) == 2 else 200)

    monkeypatch.setattr(httpx.Client, "post", post)
    assert otlp_spool.drain_once() is False  # The second file asks for backoff.
    assert clients[0] is clients[1] and clients[0].is_closed
    assert [url for url, _ in posted] == ["https://ingest.example/otlp/v1/logs"] * 2
    assert posted[0][1] != b'{"resourceLogs":[]}' and not first.exists()
    assert len(list(otlp_spool.spool_dir().glob("*.json"))) == 1


@pytest.mark.parametrize("retry", [False, True])
def test_drain_reads_only_attempted_files_in_metadata_order(monkeypatch, retry):
    directory = otlp_spool.spool_dir()
    directory.mkdir(parents=True)
    bound = agy_hooks.binding()
    for name in ("later", "b", "a"):
        path = directory / f"{name}.{bound}.json"
        path.write_text('{"resourceLogs":[]}')
        delta = 5 if name == "later" else 10
        modified = agy_hooks.time.time_ns() // 10**9 - delta
        os.utime(path, (modified, modified))
    actions = []
    read = otlp_spool._read_payload

    def read_payload(path):
        actions.append(path.name.split(".")[0])
        return read(path)

    def post(*args, **kwargs):
        actions.append("post")
        return httpx.Response(503 if retry else 200)

    monkeypatch.setattr(otlp_spool, "_read_payload", read_payload)
    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(otlp_spool, "BATCH_SIZE", 2)
    assert otlp_spool.drain_once() is (not retry)
    assert actions == (["a", "post"] if retry else ["a", "post", "b", "post"])
    assert sorted(path.name.split(".")[0] for path in directory.iterdir()) == (
        ["a", "b", "later"] if retry else ["later"]
    )


def test_drain_drops_expired_and_current_logins_invalid_files(
    tmp_path, monkeypatch, capsys
):
    directory = otlp_spool.spool_dir()
    stale = spool_one(tmp_path, monkeypatch, capsys)
    os.utime(stale, (0, 0))
    bound = otlp_spool._identity()[2]
    (directory / f"big.{bound}.json").write_text(" " * (otlp_spool.MAX_BYTES + 1))
    (directory / f"bad.{bound}.json").write_text("[]")
    private = tmp_path / "private.json"
    private.write_text('{"resourceLogs":[]}')
    (directory / f"link.{bound}.json").symlink_to(private)
    other_binding = agy_hooks.binding_of(
        {"server_url": "https://new.example", "ingest_token": "new"}
    )
    expired = directory / f"expired.{other_binding}.json"
    expired.write_text('{"resourceLogs":[]}')
    os.utime(expired, (0, 0))
    monkeypatch.setattr(
        httpx.Client, "post", lambda *a, **kw: pytest.fail("must not upload")
    )
    assert otlp_spool.drain_once()
    assert list(directory.iterdir()) == []
    assert private.exists()

    from client.auth import clear_credentials

    clear_credentials()
    assert otlp_spool.drain_once()  # Signed out: nothing to do, no backoff.


def test_spool_cap_and_clear(monkeypatch):
    monkeypatch.setattr(agy_hooks, "OTLP_MAX_FILES", 1)
    assert [spool("{}", agy_hooks.OTLP_MAX_FILES) for _ in range(2)] == [True, False]
    assert len(list(otlp_spool.spool_dir().glob("*.json"))) == 1
    otlp_spool.clear_spool()
    assert list(otlp_spool.spool_dir().iterdir()) == []


def test_spool_at_cap_reclaims_the_oldest_foreign_login_files(monkeypatch):
    directory = otlp_spool.spool_dir()
    old = agy_hooks.binding()
    assert all(agy_hooks._spool(directory, "{}", 10, bound=old) for _ in range(3))
    oldest, middle, newest = sorted(
        directory.glob("*.json"), key=lambda path: path.stat().st_mtime_ns
    )
    for offset, path in enumerate((oldest, middle, newest)):
        os.utime(path, (1_700_000_000 + offset, 1_700_000_000 + offset))

    new = sign_in()
    assert agy_hooks._spool(directory, '{"resourceLogs":[]}', 2, bound=new)
    remaining = list(directory.glob("*.json"))
    assert len(remaining) == 2
    assert not oldest.exists() and not middle.exists()
    assert newest.exists()
    assert {path.name.split(".")[-2] for path in remaining} == {old, new}


def test_drain_loop_backs_off_after_a_failure(monkeypatch):
    waits = []

    class Stop:
        def is_set(self):
            return len(waits) >= 4

        def wait(self, delay):
            waits.append(delay)

    results = iter([False, False, True, RuntimeError()])

    def drain():
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    class Thread:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(otlp_spool, "drain_once", drain)
    monkeypatch.setattr(otlp_spool.threading, "Event", Stop)
    monkeypatch.setattr(otlp_spool.threading, "Thread", Thread)
    otlp_spool.start_drain()
    assert waits == [2.0, 4.0, 1.0, 2.0]


# ----------------------------------------------------------- event spool


def write_reports() -> None:
    for number, agent in enumerate(("claude", "agy", "codex")):
        event_spool.write_report(
            SpoolReport(
                schema_version=1,
                agent=agent,
                session_id=f"session-{agent}",
                project="orchard",
                ts=agy_hooks.time.time_ns() // 1000 + number,
            )
        )


def test_an_event_an_older_server_rejects_does_not_take_the_batch_with_it(
    monkeypatch,
):
    write_reports()
    accepted, requests = [], []

    def post(url, **kwargs):
        agents = [event["agent"] for event in kwargs["json"]["events"]]
        requests.append(agents)
        if "agy" in agents:  # This server does not know the agent yet.
            return httpx.Response(422)
        accepted.extend(agents)
        return httpx.Response(200)

    monkeypatch.setattr(event_spool.httpx, "post", post)
    assert event_spool.drain_once()
    assert requests == [["claude", "agy", "codex"], ["claude"], ["agy"], ["codex"]]
    assert accepted == ["claude", "codex"]
    assert not list(event_spool.spool_dir().glob("*.json"))


@pytest.mark.parametrize("failure", [503, 401, 0])
def test_isolating_a_rejected_batch_keeps_what_could_not_be_sent(monkeypatch, failure):
    write_reports()

    def post(url, **kwargs):
        agents = [event["agent"] for event in kwargs["json"]["events"]]
        if len(agents) > 1:
            return httpx.Response(422)
        if agents == ["claude"]:
            return httpx.Response(200)
        if not failure:
            raise httpx.ConnectError("offline")
        return httpx.Response(failure)

    monkeypatch.setattr(event_spool.httpx, "post", post)
    assert event_spool.drain_once() is False
    kept = [
        SpoolReport.model_validate_json(path.read_text()).agent
        for path in event_spool.spool_dir().glob("*.json")
    ]
    assert sorted(kept) == ["agy", "codex"]
