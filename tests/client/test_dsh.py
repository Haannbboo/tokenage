import subprocess

import pytest
import yaml

from client import setup
from client.agents import DONE, FAILED, SKIPPED, dsh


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
    (patch.parent / "profiles").mkdir()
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
    assert dsh.state(root)  # Older client build remains installed.
    assert dsh.configure(root, "private", "secret") == DONE
    assert yaml.safe_load(patch.read_text()) == [
        {"id": "session-log-deepseek", "config": {"enabled": False}},
        {
            "insert": [
                {
                    "id": "tokenage",
                    "name": str(entry),
                    "config": {"tokenageHome": str(tmp_path / "tokenage")},
                }
            ]
        },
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
    "text", ["[{id: a}]", "key: value", "- invalid: [", dsh.START, "- id: a\n...\n"]
)
def test_unsupported_layout(patch, tmp_path, text):
    build(tmp_path)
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
    assert setup.agent_path("dsh") is None
    command.unlink()
    binary = tmp_path / "@deepseek-ai/dsh/lib/bin.js"
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o755)
    command.symlink_to(binary)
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
    assert dsh.configure(tmp_path, "") == DONE
    assert dsh.disable(tmp_path, None) == DONE
    assert patch.read_text() == "- id: other\n"


def test_saved_patch_and_sweep(tmp_path, patch, monkeypatch):
    build(tmp_path)
    assert setup.agent_path("dsh") is None
    (patch.parent / ".credentials.yaml").touch()
    assert setup.agent_path("dsh") == str(patch.parent)
    assert dsh.configure(tmp_path, "") == DONE
    monkeypatch.delenv("DSH_HOME")
    assert setup.plugin_configs()["dsh"] == patch
    assert dsh.state(tmp_path)
    other = tmp_path / "other"
    monkeypatch.setenv("DSH_HOME", str(other))
    other.mkdir()
    current = other / "cordis.patch.yml"
    current.write_bytes(patch.read_bytes())
    assert {current, patch} <= set(setup.plugin_configs().values())
    assert dsh.disable(tmp_path, None) == DONE
    assert not patch.exists() and dsh.START in current.read_text()


def test_symlink_and_legacy_block(tmp_path, patch):
    entry = build(tmp_path)
    target = tmp_path / "target"
    target.write_text(
        f'{dsh.START}\n- insert:\n    - id: tokenage\n      name: "{entry}"\n{dsh.END}\n'
    )
    patch.symlink_to(target)
    assert not dsh.state(tmp_path)
    assert dsh.configure(tmp_path, "") == DONE
    assert "tokenageHome" in target.read_text()
    assert dsh.disable(tmp_path, None) == DONE
    assert patch.is_symlink() and target.read_bytes() == b"[]\n"


@pytest.mark.parametrize("version", ["0.3.0-rc.2", "0.3.0-rc.3"])
def test_version_warning(tmp_path, patch, monkeypatch, capsys, version):
    build(tmp_path)
    monkeypatch.setattr(
        dsh.shutil, "which", lambda name: "/fake/@deepseek-ai/dsh/bin/dsh"
    )

    def run(args, **kwargs):
        assert args == ["/fake/@deepseek-ai/dsh/bin/dsh", "--version"]
        assert kwargs["timeout"] == 5
        return subprocess.CompletedProcess(args, 0, stdout=version + "\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert dsh.configure(tmp_path, "") == DONE
    assert ("WARNING" in capsys.readouterr().err) == (version != "0.3.0-rc.2")


@pytest.mark.parametrize("undo", [True, False])
def test_stale_home_returns_to_default(tmp_path, patch, monkeypatch, undo):
    build(tmp_path)
    profiles = patch.parent / "profiles"
    profiles.mkdir()
    assert dsh.configure(tmp_path, "") == DONE
    if undo:
        assert dsh.disable(tmp_path, None) == DONE
        assert not dsh._saved_path().exists()
    else:
        patch.unlink()
    profiles.rmdir()
    patch.parent.rmdir()
    monkeypatch.delenv("DSH_HOME")
    default = tmp_path / ".dsh"
    (default / "profiles").mkdir(parents=True)
    assert setup.agent_path("dsh") == str(default)
    assert dsh.configure(tmp_path, "") == DONE
    assert not patch.parent.exists()
    assert dsh.saved_patch() == default / patch.name
    assert setup.read_agent_states("private")["dsh"]["status"] == "ready"


def test_failed_move_preserves_old_patch(tmp_path, patch, monkeypatch):
    build(tmp_path)
    (patch.parent / "profiles").mkdir()
    assert dsh.configure(tmp_path, "") == DONE
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "new"))

    def fail(path, text):
        raise OSError

    monkeypatch.setattr(dsh, "write_private", fail)
    assert dsh.configure(tmp_path, "") == FAILED
    assert dsh.saved_patch() == patch
    assert dsh.START in patch.read_text()


def test_home_detection_does_not_probe_unrelated_dsh(tmp_path, patch, monkeypatch):
    build(tmp_path)
    (patch.parent / "profiles").mkdir()
    (tmp_path / "dsh").touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("unexpected probe")
    )
    assert setup.agent_path("dsh") == str(patch.parent)
    assert dsh.configure(tmp_path, "") == DONE


def test_invalid_build_output_is_failure(tmp_path, patch, monkeypatch):
    def bad_output(*args):
        b"\xff".decode()

    monkeypatch.setattr(dsh.plugin, "ensure_build", bad_output)
    assert dsh.configure(tmp_path, "") == FAILED
    assert not patch.exists()


def test_state_requires_current_tracker_home(tmp_path, patch, monkeypatch):
    build(tmp_path)
    assert dsh.configure(tmp_path, "") == DONE
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / "different"))
    assert not dsh.state(tmp_path)


def test_owned_patch_without_evidence(tmp_path, patch, monkeypatch):
    build(tmp_path)
    profiles = patch.parent / "profiles"
    profiles.mkdir()
    assert dsh.configure(tmp_path, "") == DONE
    profiles.rmdir()
    monkeypatch.delenv("DSH_HOME")
    assert dsh.config_path() == tmp_path / ".dsh" / patch.name
    assert patch in setup.plugin_configs().values()
    assert dsh.disable(tmp_path, None) == DONE
    assert not patch.exists()


@pytest.mark.parametrize("failure", ["pointer", "cleanup"])
def test_failed_move_keeps_both_paths_for_pruning_and_undo(
    tmp_path, patch, monkeypatch, failure
):
    build(tmp_path)
    (patch.parent / "profiles").mkdir()
    assert dsh.configure(tmp_path, "") == DONE
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "new"))
    new = dsh.config_path()
    write = dsh._write_atomic

    def fail_pointer(path, text):
        if new.exists():
            raise OSError
        write(path, text)

    with monkeypatch.context() as m:
        if failure == "pointer":
            m.setattr(dsh, "_write_atomic", fail_pointer)
        else:
            m.setattr(dsh, "_remove", lambda path: FAILED)
        assert dsh.configure(tmp_path, "") == FAILED
    assert all(dsh.START in path.read_text() for path in (patch, new))
    monkeypatch.delenv("DSH_HOME")
    (patch.parent / "profiles").rmdir()
    assert {patch, new, dsh.config_path()} <= set(setup.plugin_configs().values())
    assert dsh.disable(tmp_path, None) == DONE
    assert not patch.exists() and not new.exists()
    assert not dsh._saved_path().exists()


def test_unreadable_ledger_keeps_health_but_blocks_pruning_and_undo(patch, monkeypatch):
    def unreadable():
        raise PermissionError

    monkeypatch.setattr(dsh, "_saved", unreadable)
    assert "opencode" in setup.read_agent_states("private")
    setup.stop_untracked_agents(["dsh"], "private")
    setup.stop_untracked_agents([], "private")
    with pytest.raises(PermissionError):
        setup.plugin_configs()
    assert dsh.disable(patch, None) == FAILED


@pytest.mark.parametrize("suffix", ["", "🚀\x85\x7f"])
def test_unicode_line_separators_in_paths(patch, tmp_path, monkeypatch, suffix):
    root = tmp_path / f"root\u2028dir{suffix}"
    home = tmp_path / f"home\u2029dir{suffix}"
    monkeypatch.setenv("TOKENAGE_HOME", str(home))
    entry = build(root)
    assert dsh.configure(root, "private") == DONE
    row = yaml.safe_load(patch.read_text())[0]["insert"][0]
    assert row["name"] == str(entry)
    assert row["config"]["tokenageHome"] == str(home)
    assert dsh.state(root)
    assert dsh.disable(root, None) == DONE
    assert not patch.exists()


@pytest.mark.parametrize(
    "initial",
    [
        "",
        "[]",
        "[]\n",
        "# notes",
        "# notes\n[]\n",
        "---\n[]\n",
        "---\n[]\n...\n# tail\n",
        "---\n# notes\n[]\n",
    ],
)
def test_empty_patch_round_trip(patch, tmp_path, initial):
    build(tmp_path)
    patch.write_text(initial)
    for _ in range(2):
        assert dsh.configure(tmp_path, "") == DONE
        assert dsh.state(tmp_path)
        assert dsh.disable(tmp_path, None) == DONE
        if initial.startswith("#"):
            assert patch.read_text().startswith("# notes\n")
        if patch.exists():
            node = yaml.compose(patch.read_text(), Loader=yaml.SafeLoader)
            assert isinstance(node, yaml.SequenceNode)
            assert not node.value


def test_document_marker_preserves_user_row(patch, tmp_path):
    user = "- id: other\n"
    build(tmp_path)
    patch.write_text("---\n" + user)
    assert dsh.configure(tmp_path, "") == DONE
    assert dsh.disable(tmp_path, None) == DONE
    assert patch.read_text() == "---\n" + user


@pytest.mark.parametrize("markers", [True, False])
def test_editor_reformatted_patch(patch, tmp_path, markers):
    entry = build(tmp_path)
    user = "- id: session-log-deepseek\n  config:\n    enabled: true\n"
    assert dsh.configure(tmp_path, "") == DONE
    # String(document) spaces the flow map and moves the document comment
    # after any new settings appended by dsh-config-editor.
    row = (
        f'- insert:\n    - id: tokenage\n      name: "{entry}"\n'
        f'      config: {{ "tokenageHome": "{tmp_path / "tokenage"}" }}\n'
    )
    extra = "- id: other\n  config: !!js custom\n"
    if markers:
        row = dsh.START + "\n" + row
    patch.write_text(user + row + extra + ("\n" + dsh.END + "\n" if markers else ""))
    assert dsh.state(tmp_path)
    new = tmp_path / "upgrade"
    updated = build(new)
    assert dsh.configure(new, "") == DONE
    assert dsh.state(new)
    assert str(updated) in patch.read_text()
    assert patch.read_text().count("id: tokenage") == 1
    assert dsh.disable(new, None) == DONE
    assert patch.read_text() == user + extra


def test_modified_insert_preserves_user_settings(patch, tmp_path):
    build(tmp_path)
    assert dsh.configure(tmp_path, "") == DONE
    edited = patch.read_text().replace(dsh.END, "      disabled: true\n" + dsh.END)
    patch.write_text(edited)
    assert not dsh.state(tmp_path)
    assert dsh.configure(tmp_path, "") == SKIPPED
    assert dsh.disable(tmp_path, None) == FAILED
    assert patch.read_text() == edited


def test_unowned_insert_survives_configure_and_sweep(patch, tmp_path, capsys):
    entry = build(tmp_path)
    manual = f'- insert:\n    - id: tokenage\n      name: "{entry}"\n'
    patch.write_text(manual)
    assert dsh.configure(tmp_path, "") == SKIPPED
    assert "manual tokenage registration" in capsys.readouterr().err
    assert dsh.disable(tmp_path, None) == SKIPPED
    assert patch.read_text() == manual
    assert not dsh._saved_path().exists()


@pytest.mark.parametrize("corrupt", [False, True])
@pytest.mark.parametrize("registration", ["marked", "manual", "other-home"])
def test_disable_without_valid_ledger(
    patch, tmp_path, monkeypatch, corrupt, registration
):
    entry = build(tmp_path)
    if corrupt:
        ledger = dsh._saved_path()
        ledger.parent.mkdir(parents=True)
        ledger.write_text("{")
    if registration == "other-home":
        monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / "other"))
    block = dsh._block(entry)
    monkeypatch.setenv("TOKENAGE_HOME", str(tmp_path / "tokenage"))
    if registration == "manual":
        block = "\n".join(block.splitlines()[1:-1]) + "\n"
    user = "- id: other\n"
    patch.write_text(user + block)
    if registration == "marked":
        assert dsh.disable(tmp_path, None) == DONE
        assert patch.read_text() == user
    else:
        assert dsh.disable(tmp_path, None) == SKIPPED
        assert patch.read_text() == user + block
