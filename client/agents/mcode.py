"""MiniMax Code: a hooks-only local plugin in ``<data_dir>/plugins/tokenage``.

mcode discovers and enables plugins in its data dir by itself, so the plugin
manifest is the only file written; mcode's own config is never touched. No
token enters the plugin: the hooks spool locally and the client service
delivers with its credentials.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

from client.agents import DONE, FAILED, SKIPPED
from client.agents import info as _info
from client.agy_hooks import _prune, _write_atomic
from client.hooks import launcher_command
from client.mcode_hooks import plugin_disabled, state_dir
from client.paths import client_version, tracker_home

LABEL = "MiniMax Code"
PLUGIN_NAME = "tokenage"
MANIFEST = Path(".claude-plugin", "plugin.json")
DISABLED_HINT = "plugin disabled in MiniMax Code; run `mcode plugin enable tokenage`"

_EVENTS = {
    "SessionStart": "session-start",
    "PreToolUse": "pre-tool-use",
    "PostToolUse": "post-tool-use",
    "Stop": "stop",
}


def _saved_path() -> Path:
    return tracker_home() / "run" / "mcode.json"


def saved_plugin() -> Path | None:
    """The plugin in the profile setup last installed into."""
    saved = _saved_dir()
    return saved / "plugins" / PLUGIN_NAME if saved is not None else None


def _saved_dir() -> Path | None:
    """The data dir setup last installed into."""
    saved = _read(_saved_path()).get("data_dir")
    return Path(saved) if isinstance(saved, str) and os.path.isabs(saved) else None


def default_data_dir() -> Path:
    """MINIMAX_DATA_DIR when this process has it, else the data dir setup last
    installed into, so the service and a later shell find the same plugin."""
    value = os.environ.get("MINIMAX_DATA_DIR")
    if value and os.path.isabs(value):  # The hook ignores a relative one too.
        return Path(value)
    return _saved_dir() or Path("~/.minimax").expanduser()


def _hook_env(data_dir: Path) -> list[str]:
    # mcode strips custom variables from hooks, so both are baked in.
    return [
        f"TOKENAGE_HOME={tracker_home().absolute()}",
        f"MINIMAX_DATA_DIR={data_dir.absolute()}",
    ]


def hook_command(event: str, data_dir: Path) -> str:
    env = " ".join(shlex.quote(item) for item in _hook_env(data_dir))
    return f"env {env} {launcher_command()} hook mcode {event}"


def plugin_document(data_dir: Path) -> dict[str, Any]:
    try:
        version = client_version()
    except OSError:
        version = ""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        version = "0.1.0"
    hooks: dict[str, Any] = {}
    for name, event in _EVENTS.items():
        group: dict[str, Any] = {
            "hooks": [
                {
                    "type": "command",
                    "command": hook_command(event, data_dir),
                    "timeout": 5,
                }
            ]
        }
        if name.endswith("ToolUse"):
            group = {"matcher": "*", **group}
        hooks[name] = [group]
    return {
        "name": PLUGIN_NAME,
        "version": version,
        "description": "Usage tracking by tokenage (token counts only).",
        "author": {"name": PLUGIN_NAME},
        "hooks": hooks,
    }


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _owned(directory: Path) -> bool:
    author = _read(directory / MANIFEST).get("author")
    return isinstance(author, dict) and author.get("name") == PLUGIN_NAME


def _check(directory: Path) -> None:
    for path in (directory, directory / MANIFEST.parent, directory / MANIFEST):
        if path.is_symlink():
            raise ValueError("refusing to follow a symlink")
    for path in (directory, directory / MANIFEST.parent):
        if path.exists() and not path.is_dir():
            raise ValueError("refusing a plugin directory that is not a directory")


def state(target: str | Path) -> bool:
    """Plugin installed, with every hook spooling into this tokenage home.
    ``mcode plugin disable`` is reported apart (setup.read_agent_states). It
    holds no endpoint: the hooks spool for whichever collector the client is
    signed in to."""
    directory = Path(target).expanduser()
    data_dir = directory.parent.parent
    try:
        _check(directory)
    except (OSError, ValueError):
        return False
    if not _owned(directory):
        return False
    expected = set(_hook_env(data_dir))
    hooks = _read(directory / MANIFEST).get("hooks")
    if not isinstance(hooks, dict):
        return False

    def has_handler(groups: object, event: str) -> bool:
        for group in groups if isinstance(groups, list) else []:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            for handler in handlers if isinstance(handlers, list) else []:
                command = handler.get("command") if isinstance(handler, dict) else None
                try:
                    words = shlex.split(command) if isinstance(command, str) else []
                    if words[-3:] == ["hook", "mcode", event] and expected <= set(
                        words
                    ):
                        return True
                except ValueError:
                    continue
        return False

    return all(has_handler(hooks.get(name), event) for name, event in _EVENTS.items())


def _same_profile(one: Path, other: Path) -> bool:
    """One profile reached by two paths: ``~/.minimax`` symlinked to its real
    directory selects the same database, so it is not a switch."""
    return os.path.realpath(one) == os.path.realpath(other)


def configure(target: str | Path, logs_endpoint: str, token: str | None = None) -> int:
    directory = Path(target).expanduser()
    try:
        _check(directory)
        if (directory / MANIFEST).exists() and not _owned(directory):
            raise ValueError("refusing to replace a plugin tokenage did not install")
        data_dir = directory.parent.parent
        saved = _saved_dir()
        if saved is not None and not _same_profile(saved, data_dir):
            # One profile at a time: never orphan the old one's plugin, and
            # keep pointing at it while it is still there. A cleanup that
            # failed after the manifest was unlinked left nothing to keep, so
            # the new profile is installed rather than leaving none at all.
            old = saved / "plugins" / PLUGIN_NAME
            if _remove(old) == FAILED and (old / MANIFEST).exists():
                raise OSError("the old profile's plugin is still installed")
        (directory / MANIFEST.parent).mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_atomic(
            directory / MANIFEST,
            json.dumps(plugin_document(data_dir), indent=2) + "\n",
        )
        _saved_path().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_atomic(_saved_path(), json.dumps({"data_dir": str(data_dir.absolute())}))
    except (OSError, ValueError):
        print(
            "cannot update MiniMax Code configuration; left unchanged", file=sys.stderr
        )
        return FAILED
    if plugin_disabled(data_dir, directory):
        _info(f"{DISABLED_HINT} (plugin in {directory})")
    else:
        _info(f"MiniMax Code plugin installed in {directory}")
    return DONE


def disable(target: str | Path, expected_endpoint: str | None) -> int:
    """Remove the plugin whatever the collector, and the one in the profile
    setup last installed into when MINIMAX_DATA_DIR points elsewhere."""
    directory = Path(target).expanduser()
    codes = [_remove(directory)]
    saved = saved_plugin()
    if saved is not None and saved != directory.absolute():
        codes.append(_remove(saved))
    return FAILED if FAILED in codes else DONE if DONE in codes else SKIPPED


def _remove(directory: Path) -> int:
    """The directory is tokenage's own name; only the manifest tokenage wrote
    is deleted. A removal that failed after the manifest was unlinked is
    finished by the next one: its cursors would otherwise be reused by a
    re-enable, which would send the usage recorded while tracking was off."""
    removed = False
    try:
        if not directory.exists() and not directory.is_symlink():
            _info(f"No MiniMax Code plugin at {directory}")
        else:
            _check(directory)
            manifest = directory / MANIFEST
            if not manifest.exists():
                # An earlier removal unlinked it: nothing left to own.
                _info(f"No MiniMax Code plugin at {directory}")
            elif not _owned(directory):
                _info(
                    f"Plugin in {directory} was not installed by tokenage; left alone"
                )
                return SKIPPED
            else:
                manifest.unlink()
                removed = True
            for path in (directory / MANIFEST.parent, directory):
                if not any(path.iterdir()):
                    path.rmdir()
        states = state_dir()
        if states.is_dir() and not states.is_symlink():
            # Cursors and staged tools; a re-enable starts at the newest row.
            for path in states.glob("*.json"):
                path.unlink(missing_ok=True)
            _prune(states)  # Its locks, unless a hook holds one right now.
            if not any(states.iterdir()):
                states.rmdir()
    except (OSError, ValueError):
        print(
            "cannot update MiniMax Code configuration; cleanup incomplete",
            file=sys.stderr,
        )
        return FAILED
    if not removed:
        return SKIPPED
    _info(f"MiniMax Code plugin removed from {directory}")
    return DONE
