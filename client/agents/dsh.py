"""DeepSeek Harness loads Cordis plugins from its home patch."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from client.agents import DONE, FAILED, SKIPPED, plugin, write_private
from client.agy_hooks import _write_atomic
from client.paths import tracker_home

NAME, LABEL = "dsh", "DeepSeek Harness"
START = "# >>> tokenage (managed by `tokenage setup`; removed by undo)"
END = "# <<< tokenage"


def _saved_path() -> Path:
    return tracker_home() / "run" / "dsh.json"


def _harness_home(home: Path) -> bool:
    return (home / "profiles").is_dir() or (home / ".credentials.yaml").is_file()


def _patch(value: object) -> Path | None:
    if isinstance(value, str):
        path = Path(value)
        if path.is_absolute() and path.name == "cordis.patch.yml":
            return path
    return None


def _saved() -> tuple[Path | None, set[Path]]:
    try:
        data = json.loads(_saved_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None, set()
    if not isinstance(data, dict):
        return None, set()
    active = _patch(data.get("patch"))
    owned = data.get("owned")
    paths: set[Path] = set()
    if isinstance(owned, list):
        paths.update(path for value in owned if (path := _patch(value)))
    if active:  # Older installs saved only the active path.
        paths.add(active)
    return active, paths


def _save(active: Path | None, owned: set[Path]) -> None:
    _saved_path().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = {"patch": str(active) if active else None, "owned": sorted(map(str, owned))}
    _write_atomic(_saved_path(), json.dumps(data))


def saved_patch() -> Path | None:
    try:
        active, _ = _saved()
    except OSError:
        return None
    return active if active and _harness_home(active.parent) else None


def config_path() -> Path:
    home = os.getenv("DSH_HOME")
    if not home and (saved := saved_patch()):
        return saved
    return Path(home or "~/.dsh").expanduser().resolve() / "cordis.patch.yml"


def config_paths() -> list[Path]:
    current = config_path()
    _, owned = _saved()
    return [current, *sorted(owned - {current})]


def _harness_command(command: str | None) -> str | None:
    # The unrelated distributed shell also uses dsh and ~/.dsh.
    if command and any(
        parent.name == "dsh" and parent.parent.name == "@deepseek-ai"
        for parent in Path(command).resolve().parents
    ):
        return command
    return None


def detect(command: str | None) -> str | None:
    home = config_path().parent
    return _harness_command(command) or (str(home) if _harness_home(home) else None)


def _warn_version(command: str | None) -> None:
    if not command:
        return
    try:
        result = subprocess.run(
            [command, "--version"], capture_output=True, text=True, timeout=5
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return
    if result.returncode == 0 and result.stdout.strip() != "0.3.0-rc.2":
        print(
            "WARNING: the DeepSeek Harness plugin supports only dsh 0.3.0-rc.2",
            file=sys.stderr,
        )


def _entry(root: str | Path) -> Path:
    return Path(root).expanduser().resolve() / "plugins" / NAME / "dist" / "index.js"


def _block(entry: Path) -> str:
    config = {"tokenageHome": str(tracker_home().absolute())}
    return (
        f"{START}\n- insert:\n    - id: tokenage\n"
        f"      name: {json.dumps(str(entry), ensure_ascii=False)}\n"
        f"      config: {json.dumps(config, ensure_ascii=False)}\n{END}\n"
    )


def _parts(path: Path) -> tuple[str, str, str]:
    try:
        text = path.read_bytes().decode()
    except FileNotFoundError:
        return "", "", ""
    lines = text.splitlines(keepends=True)
    markers = [
        (i, line.rstrip())
        for i, line in enumerate(lines)
        if line.rstrip() in (START, END)
    ]
    if not markers:
        return text, "", ""
    if [mark for _, mark in markers] != [START, END]:
        raise ValueError("ambiguous tokenage markers")
    start, end = markers[0][0], markers[1][0] + 1
    block = "".join(lines[start:end])
    # Never delete a user row added between the markers.
    if (
        end - start not in (5, 6)
        or (
            end - start == 6
            and not lines[start + 4].startswith('      config: {"tokenageHome": ')
        )
        or lines[start + 1].rstrip() != "- insert:"
        or lines[start + 2].rstrip() != "    - id: tokenage"
        or not lines[start + 3].startswith("      name: ")
    ):
        raise ValueError("modified tokenage block")
    return "".join(lines[:start]), block, "".join(lines[end:])


def _updated(path: Path, entry: Path) -> str:
    before, _, after = _parts(path)
    if before and not before.endswith("\n"):
        before += "\n"
    text = before + _block(entry) + after
    # Check syntax without constructing tagged values or serializing user YAML.
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    if (
        not isinstance(node, yaml.SequenceNode)
        or node.flow_style
        or node.start_mark.column
    ):
        raise ValueError("expected a block list")
    return text


def configure(
    project_root: str | Path, logs_endpoint: str, token: str | None = None
) -> int:
    path = config_path()
    entry = _entry(project_root)
    try:
        _updated(path, entry)
        try:
            result = plugin.ensure_build(LABEL, entry.parent.parent)
        except UnicodeError:
            return plugin.warn_skip(
                LABEL, "cannot decode plugin build output", failed=True
            )
        if result != DONE:
            return result
        # Re-read after npm in case the user edited the patch during the build.
        updated = _updated(path, entry)
        saved, owned = _saved()
        # Journal the destination before installing a block. A failed pointer
        # update or cleanup must leave both builds visible to undo and pruning.
        if path not in owned:
            owned.add(path)
            _save(saved, owned)
        if not path.exists() or path.read_bytes() != updated.encode():
            write_private(path, updated)
        _save(path, owned)
        for old in owned - {path}:
            if old.resolve() != path.resolve() and _remove(old) == FAILED:
                return FAILED
        if len(owned) > 1:
            _save(path, {path})
        _warn_version(_harness_command(shutil.which("dsh")))
        return DONE
    except subprocess.TimeoutExpired:
        return plugin.warn_skip(LABEL, "plugin build timed out", failed=True)
    except (ValueError, yaml.YAMLError):
        return plugin.warn_skip(LABEL, "unsupported Cordis patch layout")
    except OSError:
        return plugin.warn_skip(LABEL, "cannot update Cordis patch", failed=True)


def disable(project_root: str | Path, expected_endpoint: str | None) -> int:
    try:
        codes = [_remove(path) for path in config_paths()]
        if FAILED in codes:
            return FAILED
        _saved_path().unlink(missing_ok=True)
    except OSError:
        return plugin.warn_skip(
            LABEL, "cannot clear saved Cordis patch path", failed=True
        )
    return DONE if DONE in codes else SKIPPED


def _remove(path: Path) -> int:
    try:
        before, block, after = _parts(path)
        if not block:
            return SKIPPED
        if (before + after).strip() or path.is_symlink():
            write_private(path, before + after)
        else:
            path.unlink()
        return DONE
    except (OSError, ValueError):
        return plugin.warn_skip(LABEL, "cannot remove Cordis plugin", failed=True)


def state(project_root: str | Path) -> bool:
    try:
        _, block, _ = _parts(config_path())
        lines = block.splitlines()
        if len(lines) != 6:
            return False
        config = json.loads(lines[4].removeprefix("      config: "))
        if config.get("tokenageHome") != str(tracker_home().absolute()):
            return False
        entry = Path(json.loads(lines[3].removeprefix("      name: ")))
        return (
            entry.parts[-4:] == ("plugins", NAME, "dist", "index.js")
            and entry.is_file()
        )
    except (OSError, ValueError, TypeError):
        return False
