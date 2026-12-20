"""DeepSeek Harness loads Cordis plugins from its home patch."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from client.agents import DONE, FAILED, SKIPPED, plugin, write_private
from client.agy_hooks import _write_atomic
from client.paths import PACKAGE_ROOT, tracker_home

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
        manifest = PACKAGE_ROOT / "plugins" / NAME / "package.json"
        supported = json.loads(manifest.read_text(encoding="utf-8"))["engines"][NAME]
        result = subprocess.run(
            [command, "--version"], capture_output=True, text=True, timeout=5
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return
    if result.returncode == 0 and result.stdout.strip() != supported:
        print(
            f"WARNING: the DeepSeek Harness plugin supports only dsh {supported}",
            file=sys.stderr,
        )


def _entry(root: str | Path) -> Path:
    return Path(root).expanduser().resolve() / "plugins" / NAME / "dist" / "index.js"


def _yaml_json(value: object) -> str:
    # PyYAML keeps JSON surrogate pairs separate. Escape only YAML-sensitive
    # controls and line breaks beyond those already escaped by JSON.
    return re.sub(
        r"[\x7f-\x9f\u2028\u2029\ufffe\uffff]",
        lambda match: f"\\u{ord(match[0]):04x}",
        json.dumps(value, ensure_ascii=False),
    )


def _block(entry: Path) -> str:
    config = {"tokenageHome": str(tracker_home().absolute())}
    return (
        f"{START}\n- insert:\n    - id: tokenage\n"
        f"      name: {_yaml_json(str(entry))}\n"
        f"      config: {_yaml_json(config)}\n{END}\n"
    )


def _managed_entry(row: yaml.Node) -> dict | None:
    # Inspect nodes first: unrelated settings may contain dsh-specific !!js tags.
    if not isinstance(row, yaml.MappingNode):
        return None
    for key, inserts in row.value:
        if key.value != "insert" or not isinstance(inserts, yaml.SequenceNode):
            continue
        for item in inserts.value:
            if not isinstance(item, yaml.MappingNode) or not any(
                k.value == "id" and v.value == "tokenage" for k, v in item.value
            ):
                continue
            entry = yaml.safe_load(yaml.serialize(item))
            if not isinstance(entry, dict):
                raise ValueError("expected a plugin mapping")
            name = entry.get("name")
            config = entry.get("config", {})
            if (
                len(row.value) != 1
                or len(inserts.value) != 1
                or not isinstance(name, str)
                or Path(name).parts[-4:] != ("plugins", NAME, "dist", "index.js")
                or entry.keys() - {"id", "name", "config"}
                or not isinstance(config, dict)
                or config.keys() - {"tokenageHome"}
            ):
                raise ValueError("modified tokenage insert")
            return entry
    return None


class _ManualRegistration(ValueError):
    pass


def _parts(
    path: Path, *, updating: bool = False, marked_only: bool = False
) -> tuple[str, dict | None, str]:
    try:
        text = path.read_bytes().decode()
    except FileNotFoundError:
        return "", None, ""
    lines = text.splitlines(keepends=True)
    markers = [i for i, line in enumerate(lines) if line.rstrip() in (START, END)]
    if marked_only and [lines[i].rstrip() for i in markers] != [START, END]:
        return text, None, ""
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    if node is None and not markers:
        return text, None, ""
    if not isinstance(node, yaml.SequenceNode) or node.start_mark.column:
        raise ValueError("expected a patch list")
    if node.flow_style:
        if node.value or markers:
            raise ValueError("expected a block list")
        tail = text[node.end_mark.index :]
        return text[: node.start_mark.index], None, tail.removeprefix("\n")

    # dsh's settings editor can reformat the insert and move its closing
    # comment past other rows. Locate the row independently of the comments.
    found = None
    for row in node.value:
        entry = _managed_entry(row)
        if entry is None:
            continue
        start = row.start_mark.line
        if found or not lines[start].startswith("- ") or row.flow_style:
            raise ValueError("ambiguous tokenage insert")
        # Block node spans include comments and whitespace before the next row.
        end = row.end_mark.line + int(bool(row.end_mark.column))
        while end > start and (
            not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
        ):
            end -= 1
        found = start, end, entry
    if not found:
        if markers:
            raise ValueError("orphan tokenage markers")
        return text, None, ""
    if updating and not markers and path not in _saved()[1]:
        raise _ManualRegistration
    start, end, entry = found
    if marked_only and not (markers[0] < start and end <= markers[1]):
        return text, None, ""
    for i in markers:
        # String(document) inserts a blank line before its closing comment.
        if lines[i].rstrip() == END and i and not lines[i - 1].strip():
            lines[i - 1] = ""
        lines[i] = ""
    return "".join(lines[:start]), entry, "".join(lines[end:])


def _updated(path: Path, entry: Path) -> str:
    before, _, after = _parts(path, updating=True)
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
    except _ManualRegistration:
        return plugin.warn_skip(
            LABEL, "found a manual tokenage registration in the Cordis patch"
        )
    except (ValueError, yaml.YAMLError):
        return plugin.warn_skip(LABEL, "unsupported Cordis patch layout")
    except OSError:
        return plugin.warn_skip(LABEL, "cannot update Cordis patch", failed=True)


def disable(project_root: str | Path, expected_endpoint: str | None) -> int:
    try:
        _, owned = _saved()
        codes = [_remove(path) for path in owned]
        if not owned:
            # Older installations may have markers but no ownership ledger.
            codes.append(_remove(config_path(), marked_only=True))
        if FAILED in codes:
            return FAILED
        _saved_path().unlink(missing_ok=True)
    except OSError:
        return plugin.warn_skip(
            LABEL, "cannot clear saved Cordis patch path", failed=True
        )
    return DONE if DONE in codes else SKIPPED


def _remove(path: Path, *, marked_only: bool = False) -> int:
    try:
        before, block, after = _parts(path, marked_only=marked_only)
        if not block or (
            marked_only
            and block.get("config", {}).get("tokenageHome")
            != str(tracker_home().absolute())
        ):
            return SKIPPED
        remaining = before + after
        if not remaining.strip() and not path.is_symlink():
            path.unlink()
        else:
            if not isinstance(
                yaml.compose(remaining, Loader=yaml.SafeLoader), yaml.SequenceNode
            ):
                remaining = before + "[]\n" + after
                if not isinstance(
                    yaml.compose(remaining, Loader=yaml.SafeLoader), yaml.SequenceNode
                ):
                    raise ValueError("invalid empty patch")
            write_private(path, remaining)
        return DONE
    except (OSError, ValueError, yaml.YAMLError):
        return plugin.warn_skip(LABEL, "cannot remove Cordis plugin", failed=True)


def state(project_root: str | Path) -> bool:
    try:
        _, entry, _ = _parts(config_path())
        return bool(
            entry
            and entry.get("config", {}).get("tokenageHome")
            == str(tracker_home().absolute())
            and Path(entry["name"]).is_file()
        )
    except (OSError, ValueError, yaml.YAMLError):
        return False
