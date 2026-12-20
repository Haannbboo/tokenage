import subprocess

import pytest
import yaml

from client import setup
from client.agents import DONE, SKIPPED, dsh


@pytest.fixture
def patch(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh home"))
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / "tokenage"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(setup, "PACKAGE_ROOT", tmp_path)
    path = dsh.config_path()
    path.parent.mkdir()
    return path


def build(root):
    entry = root / "plugins/dsh/dist/index.js"
    entry.parent.mkdir(parents=True)
    entry.touch()
    return entry


def test_configure_move_undo(patch, tmp_path):
    user = "# retain this\n- id: session-log-deepseek\n  config:\n    enabled: false\n"
    patch.write_text(user)
    build(tmp_path)
    assert "dsh" in setup.installed_agents()
    assert setup.plugin_configs()["dsh"] == patch
    for _ in range(2):
        assert dsh.configure(tmp_path, "private", "secret") == DONE
    assert setup.read_agent_states("private")["dsh"]["status"] == "ready"
    assert patch.stat().st_mode & 0o777 == 0o600
    suffix = "- id: other # comment\n"
    patch.write_text(patch.read_text() + suffix)
    root = tmp_path / "another # root"
    entry = build(root)
    assert not dsh.state(root)
    assert dsh.configure(root, "private", "secret") == DONE
    assert yaml.safe_load(patch.read_text()) == [
        {"id": "session-log-deepseek", "config": {"enabled": False}},
        {"insert": [{"id": "tokenage", "name": str(entry)}]},
        {"id": "other"},
    ]
    entry.unlink()
    assert not dsh.state(root)
    assert dsh.disable(root, None) == DONE
    assert patch.read_text() == user + suffix


def test_missing_patch_and_build(patch, tmp_path, monkeypatch):
    commands = []

    def npm(args, directory):
        commands.append(args)
        if args == ["run", "build"]:
            build(tmp_path)
        return subprocess.CompletedProcess(args, 0)

    directory = tmp_path / "plugins/dsh"
    directory.mkdir(parents=True)
    (directory / "package-lock.json").touch()
    monkeypatch.setattr(dsh.plugin, "run_npm", npm)
    assert dsh.disable(tmp_path, None) == SKIPPED
    assert dsh.configure(tmp_path, "private") == DONE
    assert commands == [["ci"], ["run", "build"]]
    assert dsh.state(tmp_path)
    assert dsh.disable(tmp_path, None) == DONE
    assert not patch.exists()


@pytest.mark.parametrize(
    "text", ["[]", "key: value", "- invalid: [", dsh.START, "- id: a\n...\n"]
)
def test_unsupported_layout(patch, tmp_path, text):
    patch.write_text(text)
    assert dsh.configure(tmp_path, "private") == SKIPPED
    assert patch.read_text() == text


def test_default_home_detection_and_tagged_patch(tmp_path, patch, monkeypatch):
    monkeypatch.delenv("DSH_HOME")
    path = tmp_path / ".dsh/cordis.patch.yml"
    assert dsh.config_path() == path
    assert setup.agent_path("dsh") is None
    command = tmp_path / "dsh"
    command.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert setup.agent_path("dsh") == str(command)
    build(tmp_path)
    path.parent.mkdir()
    original = b"- id: example\r\n  config: !!js custom\r\n"
    path.write_bytes(original)
    assert dsh.configure(tmp_path, "") == DONE
    assert dsh.disable(tmp_path, None) == DONE
    assert path.read_bytes() == original


def test_modified_block_does_not_erase_user_rows(tmp_path, patch):
    build(tmp_path)
    assert dsh.configure(tmp_path, "") == DONE
    edited = patch.read_text().replace(dsh.END, "- id: other\n" + dsh.END)
    patch.write_text(edited)
    assert dsh.configure(tmp_path, "") == SKIPPED
    assert dsh.disable(tmp_path, None) != DONE
    assert patch.read_text() == edited
