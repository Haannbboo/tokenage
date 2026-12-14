"""Claude Code: telemetry env keys in ``~/.claude/settings.json``."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from client.agents import DONE, FAILED, SKIPPED, write_private
from client.agents import info as _info
from client.hooks import update_session_hooks
from client.paths import owned_endpoint
from client.provider import report_base_url
from protocol.provider import HOST_ATTRIBUTE, PROVIDER_ATTRIBUTE, resolve

LABEL = "Claude Code"


def load_settings(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("cannot read Claude configuration; left unchanged") from exc
    if not isinstance(data, dict) or (
        "env" in data and not isinstance(data["env"], dict)
    ):
        raise ValueError("invalid Claude configuration; left unchanged")
    return data


# Only these keys are ever written by this script, so only these are removed.
_OWNED_ENV_KEYS = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "OTEL_LOGS_EXPORTER",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
)
# Merged into the user's own OTEL_RESOURCE_ATTRIBUTES: only these are ours.
_OWNED_RESOURCE_KEYS = (PROVIDER_ATTRIBUTE, HOST_ATTRIBUTE)


def _merge_resource_attributes(current: object, ours: dict[str, str]) -> str | None:
    """``current`` with our keys set to ``ours`` (others removed), in place;
    every other pair keeps its text and order. None when nothing is left."""
    pending = dict(ours)
    parts = []
    for part in current.split(",") if isinstance(current, str) else ():
        key = part.partition("=")[0].strip()
        if key in _OWNED_RESOURCE_KEYS:
            if key in pending:
                parts.append(f"{key}={pending.pop(key)}")
        elif part.strip():
            parts.append(part)
    parts += [f"{key}={value}" for key, value in pending.items()]
    return ",".join(parts) or None


def _set_resource_attributes(env: dict[str, Any], ours: dict[str, str]) -> bool:
    """Write the merged value into ``env``; True when it changed."""
    current = env.get("OTEL_RESOURCE_ATTRIBUTES")
    merged = _merge_resource_attributes(current, ours)
    if merged == current:
        return False
    if merged is None:
        env.pop("OTEL_RESOURCE_ATTRIBUTES", None)
    else:
        env["OTEL_RESOURCE_ATTRIBUTES"] = merged
    return True


def _provider_attributes(env: dict[str, Any]) -> dict[str, str]:
    url = env.get("ANTHROPIC_BASE_URL")
    provider, host = resolve(
        "anthropic", url if isinstance(url, str) else None, report_base_url()
    )
    return {PROVIDER_ATTRIBUTE: provider, **({HOST_ATTRIBUTE: host} if host else {})}


def reconcile_endpoint(
    target: str, server: str | None, endpoint: str, token: str | None
) -> bool:
    """Return whether the requested endpoint is in place."""
    path = Path(target)
    settings = load_settings(path)
    env = settings.get("env", {})
    current = env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
    if not owned_endpoint(current, server):
        return False
    headers = env.get("OTEL_EXPORTER_OTLP_HEADERS")
    _remove_token(env)
    if token:
        previous = env.get("OTEL_EXPORTER_OTLP_HEADERS")
        env["OTEL_EXPORTER_OTLP_HEADERS"] = (
            f"{previous}," if previous else ""
        ) + f"x-tokenage-token={token}"
    if current != endpoint or headers != env.get("OTEL_EXPORTER_OTLP_HEADERS"):
        env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = endpoint
        write_private(path, json.dumps(settings, indent=2) + "\n")
    return True


def refresh_provider(target: str | Path, expected_endpoint: str | None) -> bool:
    """Rewrite the provider attributes when they went stale, and only while the
    settings point at our server or relay. True when the file was written."""
    settings_path = Path(target).expanduser()
    settings = load_settings(settings_path)
    env = settings.get("env")
    if (
        not isinstance(env, dict)
        or not owned_endpoint(
            env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"), expected_endpoint
        )
        or not _set_resource_attributes(env, _provider_attributes(env))
    ):
        return False
    write_private(settings_path, json.dumps(settings, indent=2) + "\n")
    return True


def _remove_token(env: dict) -> bool:
    headers = env.get("OTEL_EXPORTER_OTLP_HEADERS")
    if isinstance(headers, str):
        remaining = [
            part
            for part in headers.split(",")
            if part.strip().partition("=")[0] != "x-tokenage-token"
        ]
        if len(remaining) != len(headers.split(",")):
            if remaining:
                env["OTEL_EXPORTER_OTLP_HEADERS"] = ",".join(remaining)
            else:
                del env["OTEL_EXPORTER_OTLP_HEADERS"]
            return True
    return False


def _disable(settings_path: Path, expected_endpoint: str | None) -> int:
    """Remove tokenage's telemetry keys and its tool-call hooks.

    A hand-written collector config is left alone: the OTLP keys are only removed
    while the endpoint is the one tokenage wrote. The hooks are identified by
    script path, so they can only be ours.
    """
    if not settings_path.exists():
        _info(f"No Claude Code settings at {settings_path}")
        return SKIPPED
    settings = load_settings(settings_path)
    env = settings.get("env")
    env = env if isinstance(env, dict) else {}
    current = env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
    changed = False
    try:
        changed = update_session_hooks(settings, "claude", remove=True)
    except ValueError:
        _info("Claude SessionStart hook removal skipped: unsupported hooks layout")
    owned = owned_endpoint(current, expected_endpoint)
    if not owned:
        note = (
            "collector unknown"
            if not expected_endpoint
            else "no matching collector; left alone"
        )
        print(f"Claude telemetry: {note}", file=sys.stderr)
    for key in _OWNED_ENV_KEYS if owned else ():
        if key in env:
            del env[key]
            changed = True
    if owned and _remove_token(env):
        changed = True
    if owned and _set_resource_attributes(env, {}):
        changed = True
    if env:
        settings["env"] = env
    else:
        settings.pop("env", None)

    if not changed:
        _info(f"No tokenage telemetry in {settings_path}")
        return SKIPPED
    write_private(settings_path, json.dumps(settings, indent=2) + "\n")
    _info(f"Claude Code telemetry removed from {settings_path}")
    return DONE


def configure(target: str | Path, logs_endpoint: str, token: str | None = None) -> int:
    settings_path = Path(target).expanduser()
    try:
        settings = load_settings(settings_path)
        env = settings.setdefault("env", {})

        desired_env = {
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": logs_endpoint,
        }
        if token:
            desired_env["OTEL_EXPORTER_OTLP_HEADERS"] = f"x-tokenage-token={token}"

        changed = False
        try:
            changed = update_session_hooks(settings, "claude")
        except ValueError:
            _info("Claude SessionStart hook skipped: unsupported hooks layout")
        for k, v in desired_env.items():
            if env.get(k) != v:
                env[k] = v
                changed = True
        if not token and _remove_token(env):
            changed = True
        if "OTEL_RESOURCE_ATTRIBUTES" not in env and os.environ.get(
            "OTEL_RESOURCE_ATTRIBUTES"
        ):
            # Settings env replaces the shell's value: keep the shell's pairs.
            env["OTEL_RESOURCE_ATTRIBUTES"] = os.environ["OTEL_RESOURCE_ATTRIBUTES"]
        if _set_resource_attributes(env, _provider_attributes(env)):
            changed = True

        if changed:
            write_private(settings_path, json.dumps(settings, indent=2) + "\n")
            _info(f"Claude Code telemetry configured in {settings_path}")
        else:
            _info(f"Claude Code telemetry already up-to-date in {settings_path}")
    except (OSError, UnicodeError, ValueError):
        print("cannot update Claude configuration; left unchanged", file=sys.stderr)
        return FAILED
    return DONE


def disable(target: str | Path, expected_endpoint: str | None) -> int:
    try:
        return _disable(Path(target).expanduser(), expected_endpoint)
    except (OSError, UnicodeError, ValueError):
        print("cannot update Claude configuration; left unchanged", file=sys.stderr)
        return FAILED
