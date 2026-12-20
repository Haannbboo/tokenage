"""DeepSeek Harness loads Cordis plugins from its home patch."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import yaml

from client.agents import DONE, SKIPPED, plugin, write_private

NAME, LABEL = "dsh", "DeepSeek Harness"
START = "# >>> tokenage (managed by `tokenage setup`; removed by undo)"
END = "# <<< tokenage"


def config_path() -> Path:
    home = os.getenv("DSH_HOME") or "~/.dsh"
    return Path(home).expanduser() / "cordis.patch.yml"


def _entry(root: str | Path) -> Path:
    return Path(root).expanduser().resolve() / "plugins" / NAME / "dist" / "index.js"


def _block(entry: Path) -> str:
    return f"{START}\n- insert:\n    - id: tokenage\n      name: {json.dumps(str(entry), ensure_ascii=False)}\n{END}\n"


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
        end - start != 5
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
        result = plugin.ensure_build(LABEL, entry.parent.parent)
        if result != DONE:
            return result
        # Re-read after npm in case the user edited the patch during the build.
        updated = _updated(path, entry)
        if not path.exists() or path.read_bytes() != updated.encode():
            write_private(path, updated)
        return DONE
    except subprocess.TimeoutExpired:
        return plugin.warn_skip(LABEL, "plugin build timed out", failed=True)
    except (ValueError, yaml.YAMLError):
        return plugin.warn_skip(LABEL, "unsupported Cordis patch layout")
    except OSError:
        return plugin.warn_skip(LABEL, "cannot update Cordis patch", failed=True)


def disable(project_root: str | Path, expected_endpoint: str | None) -> int:
    path = config_path()
    try:
        before, block, after = _parts(path)
        if not block:
            return SKIPPED
        if (before + after).strip():
            write_private(path, before + after)
        else:
            path.unlink()
        return DONE
    except (OSError, ValueError):
        return plugin.warn_skip(LABEL, "cannot remove Cordis plugin", failed=True)


def state(project_root: str | Path) -> bool:
    try:
        entry = _entry(project_root)
        _, block, _ = _parts(config_path())
        return block.rstrip() == _block(entry).rstrip() and entry.is_file()
    except (OSError, ValueError):
        return False
