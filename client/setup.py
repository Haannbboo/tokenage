"""Agent configuration: the client's job, in both installation modes.

The server never edits agent settings. This module points detected agents at a
collector and takes them back off again, through the ``client.agents`` modules
that own the file formats.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass, field
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

import yaml

from client.agents import (
    DONE,
    FAILED,
    SKIPPED,
    agy,
    claude,
    codex,
    dsh,
    kilo,
    mcode,
    opencode,
    plugin,
    traex,
)
from client.mcode_hooks import ledger_supported, plugin_disabled
from client.paths import (
    PACKAGE_ROOT,
    client_config_path,
    display_endpoint,
    is_relay_endpoint,
    relay_endpoint,
    tracker_home,
)

AGENT_MODULES = {
    "codex": codex,
    "traex": traex,
    "claude": claude,
    "opencode": opencode,
    "kilo": kilo,
    "dsh": dsh,
    "agy": agy,
    "mcode": mcode,
}
# Plugins in a known directory: swept on disable even when the command is not
# on PATH, since their modules only remove what they own.
PLUGIN_AGENTS = ("agy", "mcode", "dsh")

PLUGIN_SUFFIX = {name: plugin.tracker_suffixes(name) for name in ("opencode", "kilo")}


def agent_targets() -> dict[str, str]:
    """Agent name -> the target its module configures: a settings file, or the
    project root a plugin is built from.

    Resolved on every call so a test (or a changed HOME) is honoured.
    """
    home = Path.home()
    return {
        "codex": str(home / ".codex" / "config.toml"),
        "traex": str(home / ".trae" / "traecli.toml"),
        "claude": str(home / ".claude" / "settings.json"),
        "opencode": str(PACKAGE_ROOT),
        "kilo": str(PACKAGE_ROOT),
        "dsh": str(PACKAGE_ROOT),
        "agy": str(home / ".gemini" / "config" / "plugins" / "tokenage"),
        "mcode": str(mcode.default_data_dir() / "plugins" / mcode.PLUGIN_NAME),
    }


def _json_plugin_configs() -> dict[str, Path]:
    home = Path.home()
    return {
        "opencode": home / ".config" / "opencode" / "opencode.json",
        "kilo": home / ".config" / "kilo" / "opencode.json",
    }


def plugin_configs() -> dict[str, Path]:
    """Files install.sh checks before pruning a referenced plugin build."""
    paths = dsh.config_paths()
    return {
        **_json_plugin_configs(),
        "dsh": paths[0],
        **{f"dsh_saved_{i}": path for i, path in enumerate(paths[1:])},
    }


def agent_path(name: str) -> str | None:
    """Path to the agent's command, or None when it is not installed."""
    path = shutil.which(name)
    if path is None and name == "traex":
        for command in ("trae-cli", "traecli"):
            if executable := shutil.which(command):
                return executable
        # The Trae IDE also installs a launcher named trae.
        return shutil.which("trae") if Path(agent_targets()[name]).is_file() else None
    if name == "dsh":
        return dsh.detect(path)
    if path is None and name == "kilo":
        # Kilo's installer only adds ~/.kilo/bin to PATH via the shell rc file,
        # which a background service never sources.
        fallback = Path.home() / ".kilo" / "bin" / "kilo"
        path = str(fallback) if fallback.exists() else None
    if path is None and name == "agy":
        # Same for Antigravity's installer locations.
        home = Path.home()
        for fallback in (
            home / ".local" / "bin" / "agy",
            home / ".gemini" / "antigravity-cli" / "bin" / "agy",
        ):
            if fallback.is_file() and os.access(fallback, os.X_OK):
                return str(fallback)
    if path is None and name == "mcode":
        fallback = Path.home() / ".minimax-code" / "bin" / "mcode"
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return str(fallback)
    return path


def installed_agents() -> list[str]:
    return [name for name in AGENT_MODULES if agent_path(name)]


def chosen_agents() -> list[str] | None:
    """The agents picked at login (client.yaml ``agents:``), or None before any
    pick: then every detected agent is tracked."""
    try:
        data = yaml.safe_load(client_config_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    agents = data.get("agents") if isinstance(data, dict) else None
    if not isinstance(agents, list):
        return None
    return [name for name in AGENT_MODULES if name in agents]


def agents_to_track() -> list[str]:
    chosen = chosen_agents()
    detected = installed_agents()
    return detected if chosen is None else [n for n in detected if n in chosen]


def save_chosen_agents(agents: list[str]) -> None:
    """Splice the agent choice while preserving other settings and nearby comments.

    Reject layouts that cannot be safely spliced, without changing the file.
    """
    path = client_config_path()
    if path.is_symlink():
        raise ValueError("refusing to replace a symlinked client config")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    data = yaml.safe_load(text) or {}
    root = yaml.compose(text)
    if root is not None and not isinstance(root, yaml.MappingNode):
        raise ValueError(f"{path} must be a mapping")
    lines = text.splitlines(keepends=True)
    for key, value in root.value if root is not None else []:
        if key.value == "agents":
            end = value.end_mark.line + bool(value.end_mark.column)
            while end > key.start_mark.line + 1 and (
                not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
            ):
                end -= 1
            del lines[key.start_mark.line : end]
            break
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f"agents: [{', '.join(agents)}]\n")
    new_text = "".join(lines)
    expected = {**data, "agents": agents}
    try:
        matches = yaml.safe_load(new_text) == expected
    except yaml.YAMLError as exc:
        raise ValueError("agent choice would make the config invalid") from exc
    if not matches:
        raise ValueError("agent choice cannot be saved without changing other settings")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".client-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def intended_endpoint() -> str | None:
    """The collector recorded at login, or None. Offline and cheap, because
    `status` asks on every run. `setup` uses `discover_collector`, which can ask.
    """
    from client.auth import stored_collector

    return stored_collector()


def discover_collector() -> str | None:
    from client.auth import discover_collector as _discover

    return _discover()


class _SignedOut(Exception):
    pass


class _LoginChanged(Exception):
    pass


def _check_login(expected: dict[str, Any]) -> dict[str, Any]:
    from client.auth import load_credentials

    current = load_credentials()
    if (
        not current
        or not isinstance(current.get("ingest_token"), str)
        or not current["ingest_token"]
    ):
        raise _SignedOut
    if any(
        current.get(key) != expected.get(key)
        for key in ("server_url", "cli_token", "ingest_token")
    ):
        raise _LoginChanged
    return current


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return {}


def _plugin_endpoint(
    config: dict[str, Any], suffix: str | tuple[str, ...]
) -> str | None:
    """First tracker plugin entry wins, matching the server's setup-health check.

    An entry with no ``endpoint`` option has no collector (the plugin stays
    inert), so it reports as not configured.
    """
    entries = config.get("plugin")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if isinstance(entry, str):
            entry_path = entry
        elif isinstance(entry, list) and entry and isinstance(entry[0], str):
            entry_path = entry[0]
        else:
            continue
        if not entry_path.replace("\\", "/").rstrip("/").endswith(suffix):
            continue
        if isinstance(entry, list) and len(entry) >= 2 and isinstance(entry[1], dict):
            endpoint = entry[1].get("endpoint")
            return endpoint if isinstance(endpoint, str) and endpoint else None
        return None
    return None


def _health(configured: bool, endpoint: str | None, expected: str | None) -> dict:
    # An unknown target is not a wrong one. A machine that signed in before the
    # server published its collector cannot tell whether an agent is right, and
    # must not be told the agent is broken for that.
    matches: bool | None = None
    if not configured:
        status = "missing_config"
        matches = False if expected else None
    elif not expected:
        status = "configured"
    else:
        matches = endpoint == expected
        status = "ready" if matches else "wrong_endpoint"
    return {
        "configured": configured,
        "endpoint_matches": matches,
        "configured_endpoint": endpoint,
        "expected_endpoint": expected,
        "status": status,
    }


def read_agent_states(expected_endpoint: str | None) -> dict[str, dict[str, Any]]:
    """Per-agent wiring state, with the same semantics as ``/local/setup-health``.

    ``tokenage status`` reports this, so the CLI and the dashboard cannot
    disagree about whether an agent is wired.
    """
    claude_env = _read_json(Path(agent_targets()["claude"])).get("env")
    claude_env = claude_env if isinstance(claude_env, dict) else {}
    claude_endpoint = claude_env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
    claude_configured = (
        claude_env.get("CLAUDE_CODE_ENABLE_TELEMETRY") in ("1", "true", "True", True)
        and claude_env.get("OTEL_LOGS_EXPORTER") == "otlp"
        and isinstance(claude_endpoint, str)
    )

    native = {"claude": (claude_configured, claude_endpoint)}
    for name in CODEX_AGENTS:
        config = _read_toml(Path(agent_targets()[name]))
        otel = config.get("otel")
        http = codex._http_exporter(config)
        endpoint = http.get("endpoint")
        configured = (
            isinstance(endpoint, str)
            and isinstance(otel, dict)
            and otel.get("enabled") is not False
            and http.get("enabled") is not False
        )
        native[name] = (configured, endpoint)

    relay = None
    if expected_endpoint and any(is_relay_endpoint(url) for _, url in native.values()):
        from client.relay import live_port

        if (port := live_port()) is not None:
            relay = relay_endpoint(port)
    states = {
        name: _health(
            configured,
            endpoint if isinstance(endpoint, str) else None,
            relay if relay and endpoint == relay else expected_endpoint,
        )
        for name, (configured, endpoint) in native.items()
    }
    configs = _json_plugin_configs()
    for name, suffixes in PLUGIN_SUFFIX.items():
        endpoint = _plugin_endpoint(_read_json(configs[name]), suffixes)
        states[name] = _health(endpoint is not None, endpoint, expected_endpoint)
    # The plugin holds no endpoint: its hooks spool for whichever collector the
    # client is signed in to, so an enabled plugin is wired for this one.
    dsh_configured = dsh.state(PACKAGE_ROOT)
    states["dsh"] = _health(
        dsh_configured, expected_endpoint if dsh_configured else None, expected_endpoint
    )
    agy_configured = agy.state(agent_targets()["agy"])
    states["agy"] = _health(
        agy_configured,
        expected_endpoint if agy_configured else None,
        expected_endpoint,
    )
    target = Path(agent_targets()["mcode"])
    mcode_configured = mcode.state(target)
    states["mcode"] = _health(
        mcode_configured,
        expected_endpoint if mcode_configured else None,
        expected_endpoint,
    )
    if mcode_configured and plugin_disabled(target.parent.parent, target):
        # Turned off in mcode, which only `mcode plugin enable` undoes.
        states["mcode"].update(status="plugin_disabled", endpoint_matches=False)
    elif mcode_configured and ledger_supported(target.parent.parent) is False:
        # Installed, but this mcode keeps usage where the hooks cannot read it.
        states["mcode"].update(status="unsupported", endpoint_matches=False)
    saved = chosen_agents()
    if saved is not None:
        for name in installed_agents():
            if name not in saved:
                states[name].update(status="not_tracked", endpoint_matches=None)
    return states


CODEX_AGENTS = ("codex", "traex")
NATIVE_AGENTS = ("claude", *CODEX_AGENTS)
# ponytail: Allow for service launch and slow imports on managed machines.
RELAY_WAIT_SECONDS = 30


def proxy_notice(name: str) -> str:
    return f"{AGENT_MODULES[name].LABEL} exports directly because a proxy is set. Add 127.0.0.1 to NO_PROXY and rerun tokenage setup."


@contextmanager
def wiring_lock():
    """Serialize setup/login writes with the service's endpoint repairs."""
    from client.agy_hooks import _lock

    home = tracker_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(_lock(home / "wiring.lock"), "r+"):
        yield


def relay_opt_in(name: str) -> Path:
    return tracker_home() / f"relay-{name}"


def codex_direct_marker(name: str) -> Path:
    # The service does not inherit the shell environment used by setup.
    return tracker_home() / f"{name}-proxy-direct"


def _codex_uses_proxy() -> bool:
    keys: tuple[str, ...] = ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    if not any(os.getenv(key) for key in keys):
        return False
    # The exporter connects to the numeric address, so localhost alone is insufficient.
    # Codex's HTTP client picks NO_PROXY by presence, even when empty, and only
    # falls back to no_proxy when NO_PROXY is unset; match that exactly.
    for entry in os.environ.get("NO_PROXY", os.environ.get("no_proxy", "")).split(","):
        if entry.strip() == "*":
            return False
        try:
            if ip_address("127.0.0.1") in ip_network(entry.strip(), strict=False):
                return False
        except ValueError:
            continue
    return True


def _available_relay(*, start_service: bool, wait: bool = True) -> str | None:
    from client import service
    from client.relay import live_port

    try:
        if (port := live_port()) is not None:
            return relay_endpoint(port)
        if not wait:
            return None
        service_update = os.environ.get("TOKENAGE_SERVICE_UPDATE") == "1"
        if not service_update and not (status := service.service_status())["running"]:
            manager = status["manager"]
            unit = service.unit_path() if manager == "systemd" else service.plist_path()
            if (
                not start_service
                or not manager
                or unit.exists()
                or service.start() != 0
            ):
                return None
        waiting = False
        deadline = time.monotonic() + RELAY_WAIT_SECONDS
        while time.monotonic() < deadline:
            if not service_update and not waiting:
                print("  Waiting for the local OTLP relay...", flush=True)
                waiting = True
            time.sleep(0.1)
            if (port := live_port()) is not None:
                return relay_endpoint(port)
        if service_update:
            return None
        print(
            "Local OTLP relay is not ready yet. Agents export directly for "
            "now; the service switches them to the relay once it is running, "
            "and if it does not, running `tokenage client restart` retries it.",
            file=sys.stderr,
        )
    except Exception:
        pass  # A missing or unavailable service leaves direct export working.
    return None


def wire_agents(
    *,
    logs_endpoint: str,
    token: str | None,
    agents: list[str] | None = None,
    start_service: bool = True,
    preserved: list[str] | None = None,
    failed: list[str] | None = None,
    expected: dict[str, Any] | None = None,
) -> list[str]:
    """Point agents (by default the tracked ones) at a collector. Returns the
    agents that were wired."""
    if not logs_endpoint:
        return []
    wired: list[str] = []
    selected = agents if agents is not None else agents_to_track()
    direct = (
        set(selected).intersection(CODEX_AGENTS)
        if token and _codex_uses_proxy()
        else set()
    )
    service_update = os.environ.get("TOKENAGE_SERVICE_UPDATE") == "1"
    if service_update:
        # The service lacks the proxy variables from the user's shell.
        direct.update(
            name
            for name in CODEX_AGENTS
            if name in selected and codex_direct_marker(name).exists()
        )
    eligible = {
        name
        for name in selected
        if token and name in NATIVE_AGENTS and name not in direct
    }
    # Login waits only after starting the service in finish_login_relay.
    relay = (
        _available_relay(start_service=start_service, wait=start_service)
        if eligible
        else None
    )
    for name in selected:
        with wiring_lock():
            if expected is not None:
                _check_login(expected)
            # A proxy marker may have appeared during the relay wait.
            if (
                service_update
                and name in eligible
                and name in CODEX_AGENTS
                and codex_direct_marker(name).exists()
            ):
                direct.add(name)
                eligible.discard(name)
            if service_update and relay is None and name in eligible:
                state = read_agent_states(None)[name]
                if state["configured"] and is_relay_endpoint(
                    state["configured_endpoint"]
                ):
                    if preserved is not None:
                        preserved.append(name)
                    continue
            local = relay if name in eligible else None
            code = AGENT_MODULES[name].configure(
                agent_targets()[name], local or logs_endpoint, None if local else token
            )
            if code == DONE and name in CODEX_AGENTS and token:
                marker = codex_direct_marker(name)
                if name in direct:
                    relay_opt_in(name).unlink(missing_ok=True)
                    marker.touch(mode=0o600)
                    print(proxy_notice(name))
                elif not service_update:
                    marker.unlink(missing_ok=True)
            # Let the service upgrade a temporary direct endpoint on its next check.
            if name in eligible and code == DONE:
                relay_opt_in(name).touch(mode=0o600)
        if code == DONE:
            wired.append(name)
        else:
            if code == FAILED and failed is not None:
                failed.append(name)
            status = "skipped" if code == SKIPPED else "failed"
            print(f"warning: wiring {name} {status}", file=sys.stderr)
    return wired


def finish_login_relay(wired: list[str], server: str) -> None:
    """A first login starts the service only after successful wiring."""
    pending = [
        name
        for name in wired
        if name in NATIVE_AGENTS
        and not (name in CODEX_AGENTS and codex_direct_marker(name).exists())
    ]
    if pending and (relay := _available_relay(start_service=False)):
        with wiring_lock():
            for name in pending:
                if name in CODEX_AGENTS and codex_direct_marker(name).exists():
                    continue
                if AGENT_MODULES[name].reconcile_endpoint(
                    agent_targets()[name], server, relay, None
                ):
                    relay_opt_in(name).touch(mode=0o600)


@wiring_lock()
def stop_untracked_agents(
    chosen: list[str], expected_endpoint: str, *, expected: dict[str, Any] | None = None
) -> None:
    """Remove owned wiring from detected agents outside the pick.

    Plugin agents are always swept: see PLUGIN_AGENTS.
    """
    if expected is not None:
        _check_login(expected)
    targets = agent_targets()
    stopped = []
    for name in NATIVE_AGENTS:
        if name not in chosen:
            relay_opt_in(name).unlink(missing_ok=True)
            if (
                name in CODEX_AGENTS
                and os.environ.get("TOKENAGE_SERVICE_UPDATE") != "1"
            ):
                codex_direct_marker(name).unlink(missing_ok=True)
    states = read_agent_states(expected_endpoint)
    detected = installed_agents()
    detected += [name for name in PLUGIN_AGENTS if name not in detected]
    for name in detected:
        if name in chosen:
            continue
        plugin_targets = [Path(targets[name])]
        if name == "dsh":
            try:
                plugin_targets = dsh.config_paths()
            except OSError:
                # Let disable report the unreadable ledger and continue the sweep.
                plugin_targets = []
        if name == "mcode" and (saved := mcode.saved_plugin()):
            plugin_targets.append(saved)  # disable sweeps it too.
        if (
            not plugin_targets
            or (
                name in PLUGIN_AGENTS
                and any(path.exists() or path.is_symlink() for path in plugin_targets)
            )
            or states[name]["configured_endpoint"] == expected_endpoint
            or (
                name in NATIVE_AGENTS
                and is_relay_endpoint(states[name]["configured_endpoint"])
            )
        ):
            code = AGENT_MODULES[name].disable(targets[name], expected_endpoint)
            if code == DONE:
                stopped.append(name)
            elif code != SKIPPED:
                print(f"warning: stopping tracking {name} failed", file=sys.stderr)
    if stopped:
        print("stopped tracking: " + ", ".join(stopped))


@dataclass
class DisableResult:
    unknown_collector: bool = False
    removed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


@wiring_lock()
def disable_agents(*, expected_endpoint: str | None = None) -> DisableResult:
    """Remove tokenage's telemetry settings from the agents it manages.

    Remove settings only when their collector matches this installation's known
    endpoint. Unknown ownership leaves telemetry settings untouched; hooks
    tokenage owns are still removed.
    """
    outcome = DisableResult()
    for name in NATIVE_AGENTS:
        relay_opt_in(name).unlink(missing_ok=True)
        if name in CODEX_AGENTS:
            codex_direct_marker(name).unlink(missing_ok=True)
    agents = installed_agents()
    if not expected_endpoint and agents:
        states = read_agent_states(None)
        outcome.unknown_collector = any(
            name not in NATIVE_AGENTS
            or not is_relay_endpoint(states[name]["configured_endpoint"])
            for name in agents
        )
    if outcome.unknown_collector:
        print(
            "warning: collector unknown. Only relay settings and owned hooks can be removed.",
            file=sys.stderr,
        )
    agents += [name for name in PLUGIN_AGENTS if name not in agents]
    targets = agent_targets()
    for name in agents:
        code = AGENT_MODULES[name].disable(targets[name], expected_endpoint)
        if code == DONE:
            outcome.removed.append(name)
        else:
            (outcome.skipped if code == SKIPPED else outcome.failed).append(name)
    return outcome


# Distinct from 1 so the installer can tolerate a signed-out machine.
EXIT_NOT_SIGNED_IN = 3


def run_setup(*, disable: bool) -> int:
    """``tokenage setup`` — wire, or un-wire, the agents found on this machine."""
    if disable:
        from client.event_spool import clear_spool as clear_events
        from client.otlp_spool import clear_spool as clear_otlp

        def clear_spool() -> bool:
            clear_events()
            return clear_otlp()

    agents = installed_agents()
    if not agents and not disable:
        print("No tracked agents detected; nothing to wire.")
        return 0
    if disable:
        try:
            expected = intended_endpoint()
        except ValueError:
            # Still remove endpoint-independent wiring.
            expected = None
        outcome = disable_agents(expected_endpoint=expected)
        if not clear_spool():
            print(
                "  warning   could not purge all spooled usage; it will retry",
                file=sys.stderr,
            )
        if outcome.removed:
            print("  un-wired  " + ", ".join(outcome.removed))
        elif not outcome.failed:
            print("No matching telemetry removed; agent settings left unchanged.")
        if outcome.failed:
            print("  un-wiring failed: " + ", ".join(outcome.failed), file=sys.stderr)
        return 1 if outcome.failed or outcome.unknown_collector else 0

    try:
        return _setup_signed_in()
    except _SignedOut:
        print("Not signed in. Run tokenage login --server URL.", file=sys.stderr)
        return EXIT_NOT_SIGNED_IN
    except _LoginChanged:
        print("Login changed. Stopping setup.", file=sys.stderr)
        return 0 if os.environ.get("TOKENAGE_SERVICE_UPDATE") == "1" else 1


def _setup_signed_in() -> int:
    from client.auth import load_credentials
    from client.update_notice import update_binding

    credentials = load_credentials() or {}
    binding = os.environ.get("TOKENAGE_UPDATE_BINDING")
    if not credentials:
        raise _SignedOut
    if os.environ.get("TOKENAGE_SERVICE_UPDATE") == "1" and binding is not None:
        if binding != update_binding(
            credentials.get("server_url", ""), credentials.get("cli_token", "")
        ):
            raise _LoginChanged
    # Discovery caches a moved collector. Read its endpoint and token together.
    discover_collector()
    snapshot = _check_login(credentials)
    endpoint = snapshot.get("otlp_logs_endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        print(
            "No server configured. Run tokenage login --server URL.",
            file=sys.stderr,
        )
        return 1
    token = snapshot["ingest_token"]
    print(f"  collector   {display_endpoint(endpoint)}")
    chosen = agents_to_track()
    stop_untracked_agents(chosen, endpoint, expected=snapshot)
    if not chosen:
        print("No detected agent is chosen to track; run tokenage login to choose.")
        return 0
    preserved: list[str] = []
    failed: list[str] = []
    wired = wire_agents(
        logs_endpoint=endpoint,
        token=token,
        agents=chosen,
        preserved=preserved,
        failed=failed,
        expected=snapshot,
    )
    if preserved:
        print("  unchanged   " + ", ".join(preserved))
    if wired:
        print("  wired       " + ", ".join(wired))
    elif not preserved:
        print("  no agents could be wired")
    return 1 if failed or not (wired or preserved) else 0
