"""The per-device client service.

A user-level background process that owns device-local work. It listens only on
loopback for native OTLP and optional proxy traffic. It reports this machine's
client/agent status to the server it signed in to.

The OS supervises it: a systemd user unit on Linux, a launchd agent on macOS.
``tokenage client start|stop|restart|status`` drive that manager, and the unit
restarts the service after a crash and at user login. ``run`` is the foreground
loop the manager executes; run it under your own supervisor where neither
exists. ``login`` and the installer start it, and it runs on every device, with
or without a server component on the same machine.
"""

from __future__ import annotations

import json
import logging
import os
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from client import update
from client.auth import save_private_object
from client.auto_update import UpdateState, enabled
from client.paths import (
    PACKAGE_ROOT,
    client_commit,
    client_root,
    client_version,
    display_endpoint,
    is_relay_endpoint,
    relay_endpoint,
    tracker_home,
)
from client.setup import (
    AGENT_MODULES,
    CODEX_AGENTS,
    NATIVE_AGENTS,
    agent_path,
    agent_targets,
    agents_to_track,
    chosen_agents,
    codex_direct_marker,
    intended_endpoint,
    read_agent_states,
    relay_opt_in,
    wiring_lock,
)
from client.update_notice import read_update, update_binding
from protocol.device_status import (
    ClientVersions,
    DeviceStatusReport,
    DeviceStatusResponse,
)

CHECK_INTERVAL_SECONDS = 60.0
REPORT_TIMEOUT_SECONDS = 10.0
PROXY_WAIT_SECONDS = 10.0
# Agents whose provider lives in their own settings (the hooks resolve theirs).
PROVIDER_CARRIERS = (*NATIVE_AGENTS, "opencode", "kilo")

UNIT_NAME = "tokenage-client.service"
LAUNCHD_LABEL = "ai.tokenage.client"

logger = logging.getLogger("tokenage.client.service")


def state_path() -> Path:
    """The daemon's last-check record, shown by ``status``.

    Structure: ``{"last_check_at": int | null, "last_report_at": int | null,
    "last_report_status": str | null, "update": ...}`` (unix seconds). The daemon rewrites it
    atomically on every check. Liveness comes from the OS service manager, never
    from this file.
    """
    return tracker_home() / "run" / "client.json"


def log_path() -> Path:
    return tracker_home() / "logs" / "client.log"


def _read_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(state: dict[str, Any]) -> None:
    # The proxy records its own "proxy" entry in this file; don't clobber it.
    if "proxy" not in state and isinstance(_read_state().get("proxy"), dict):
        state = {**state, "proxy": _read_state()["proxy"]}
    save_private_object(state_path(), state)


# ------------------------------------------------------------ OS service manager


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _manager() -> str | None:
    """ "systemd", "launchd", or None when this machine has no user service manager.

    systemd counts only when ``systemctl --user`` really works: WSL1, containers
    and SSH sessions without a user bus have the binary but not a manager.
    """
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        try:
            if _run(["systemctl", "--user", "show-environment"]).returncode == 0:
                return "systemd"
        except OSError:
            pass
    return None


def _launcher() -> Path | None:
    found = shutil.which("tokenage")
    if found:
        return Path(found)
    bin_dir = os.environ.get("TOKENAGE_BIN_DIR", "~/.local/bin")
    candidate = Path(bin_dir).expanduser() / "tokenage"
    return candidate if candidate.is_file() else None


def _service_env() -> dict[str, str]:
    env = {
        "TOKENAGE_SUPERVISED": "1",
        "TOKENAGE_HOME": str(tracker_home()),
        "TOKENAGE_SKIP_BANNER": "1",
    }
    # systemd/launchd start services with a bare PATH, so agents installed in
    # ~/.local/bin and the like would read as missing; keep the user's PATH
    # from when the service was installed (`client start` rewrites it).
    for key in ("TOKENAGE_ROOT", "PATH"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / UNIT_NAME


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def _unit_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + escaped.replace("$", "$$") + '"'


def render_unit(launcher: Path) -> str:
    env = "".join(
        f"Environment={_unit_quote(f'{k}={v}')}\n" for k, v in _service_env().items()
    )
    return (
        "[Unit]\nDescription=tokenage client service\n\n"
        f"[Service]\nType=simple\nExecStart={_unit_quote(str(launcher))} client run\n"
        f"{env}Restart=on-failure\nRestartSec=10\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def render_plist(launcher: Path) -> bytes:
    return plistlib.dumps(
        {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": [str(launcher), "client", "run"],
            "EnvironmentVariables": _service_env(),
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 10,
            "StandardOutPath": str(log_path()),
            "StandardErrorPath": str(log_path()),
        }
    )


def _write_if_changed(path: Path, content: bytes) -> bool:
    try:
        if path.read_bytes() == content:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return True


def _fail(message: str) -> int:
    print(f"tokenage: {message}", file=sys.stderr)
    return 1


def _unsupported() -> int:
    return _fail(
        "no user service manager here (needs systemd --user or launchd). "
        "Run `tokenage client run` under your own supervisor "
        "(tmux, nohup, a container entrypoint...)."
    )


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _launchd_loaded() -> bool:
    return (
        _run(["launchctl", "print", f"{_gui_domain()}/{LAUNCHD_LABEL}"]).returncode == 0
    )


def _launchd_bootout():
    return _run(["launchctl", "bootout", f"{_gui_domain()}/{LAUNCHD_LABEL}"])


def start(*, restart: bool = False) -> int:
    """Install the unit/agent (rewritten when its contents change), enable it at
    login and start it. ``restart`` also bounces an already running service."""
    manager = _manager()
    if manager is None:
        return _unsupported()
    launcher = _launcher()
    if launcher is None:
        return _fail(
            "could not find the tokenage launcher on PATH or in "
            "$TOKENAGE_BIN_DIR (~/.local/bin); install it first"
        )
    log_path().parent.mkdir(parents=True, exist_ok=True)
    if manager == "systemd":
        changed = _write_if_changed(unit_path(), render_unit(launcher).encode())
        steps = [["systemctl", "--user", "daemon-reload"]] if changed else []
        steps.append(["systemctl", "--user", "enable", "--now", UNIT_NAME])
        if changed or restart:
            steps.append(["systemctl", "--user", "restart", UNIT_NAME])
    else:
        changed = _write_if_changed(plist_path(), render_plist(launcher))
        was_loaded = _launchd_loaded()
        bootout_error = None
        enable_error = None
        if changed or restart:
            result = _launchd_bootout()
            if result.returncode and was_loaded:
                bootout_error = (
                    result.stderr or result.stdout
                ).strip() or "bootout failed"
        steps = [["launchctl", "enable", f"{_gui_domain()}/{LAUNCHD_LABEL}"]]
    for cmd in steps:
        result = _run(cmd)
        if result.returncode != 0:
            message = (
                f"could not start the client service ({' '.join(cmd)}): "
                f"{(result.stderr or result.stdout).strip()}"
            )
            if manager == "launchd" and (changed or restart):
                enable_error = message
            else:
                return _fail(message)
    if manager == "launchd" and (changed or restart or not was_loaded):
        cmd = ["launchctl", "bootstrap", _gui_domain(), str(plist_path())]
        for attempt in range(5):
            result = _run(cmd)
            if result.returncode == 0 and _launchd_loaded():
                break
            if attempt < 4:
                time.sleep(0.2)
        else:
            return _fail(
                f"could not start the client service ({' '.join(cmd)}): {(result.stderr or result.stdout).strip()}"
            )
    if manager == "launchd" and enable_error is not None:
        return _fail(enable_error)
    if manager == "launchd" and bootout_error is not None:
        return _fail(f"could not stop the client service: {bootout_error}")
    if manager == "launchd" and not _launchd_loaded():
        return _fail("client service did not load")
    print(f"  started   client service ({manager})")
    print(f"  log       {log_path()}")
    _print_proxy()
    return 0


def _print_proxy() -> None:
    """Show the proxy's outcome once the fresh service has recorded it."""
    from client.proxy.runtime import live_proxy_state, proxy_line

    deadline = time.monotonic() + PROXY_WAIT_SECONDS
    state = live_proxy_state()
    while state is None and time.monotonic() < deadline:
        time.sleep(0.2)
        state = live_proxy_state()
    line = proxy_line(state)
    if line:
        print(f"  proxy     {line}")


def stop() -> int:
    """Stop the service and disable its start at login; ``start`` re-enables."""
    manager = _manager()
    if manager is None:
        return _unsupported()
    if manager == "systemd":
        result = _run(["systemctl", "--user", "disable", "--now", UNIT_NAME])
        # A unit that was never installed is already stopped.
        if result.returncode != 0 and unit_path().exists():
            return _fail(f"could not stop the client service: {result.stderr.strip()}")
    else:
        _launchd_bootout()
        _run(["launchctl", "disable", f"{_gui_domain()}/{LAUNCHD_LABEL}"])
    _reconcile_relay(stopping=True)
    print("  stopped   client service")
    return 0


def restart() -> int:
    return start(restart=True)


def _manager_active(manager: str | None) -> bool:
    if manager == "systemd":
        return (
            _run(["systemctl", "--user", "is-active", "--quiet", UNIT_NAME]).returncode
            == 0
        )
    if manager == "launchd":
        return _launchd_loaded()
    return False


def restart_if_running() -> int:
    """Installer upgrade hook: bounce live services, preserve stopped ones."""
    if _manager_active(_manager()):
        return restart()
    # Clean up without enabling a deliberately stopped unit.
    from client.retirement import cleanup_once

    cleanup_once()
    return 0


def service_status() -> dict[str, Any]:
    from client.proxy.runtime import live_proxy_state

    manager = _manager()
    state = _read_state()
    running = _manager_active(manager)
    return {
        "running": running,
        "manager": manager,
        "log": str(log_path()),
        "client_version": client_version(),
        "client_commit": client_commit(),
        "last_check_at": state.get("last_check_at"),
        "last_report_at": state.get("last_report_at"),
        "last_report_status": state.get("last_report_status"),
        # The manager says the service lives; the recorded pid says the proxy
        # record is its own, not a dead predecessor's.
        "proxy": live_proxy_state() if running else None,
    }


def health_payload() -> dict[str, Any]:
    """The device's status: build, detected agents and collector wiring.

    The same payload is printed locally and sent to the server, wherever that
    runs. Endpoints are redacted (no credentials or private paths), so nothing
    about this machine's layout leaves it.
    """
    states = read_agent_states(intended_endpoint())
    report = DeviceStatusReport.model_validate(
        {
            "device_name": (socket.gethostname() or "device")[:64],
            "client_version": client_version(),
            "client_commit": client_commit(),
            "collected_at": int(time.time()),
            "agents": {
                name: {
                    **states[name],
                    "configured_endpoint": display_endpoint(
                        states[name].get("configured_endpoint")
                    ),
                    "expected_endpoint": display_endpoint(
                        states[name].get("expected_endpoint")
                    ),
                }
                for name in AGENT_MODULES
            },
            "detected": {
                name: {"found": agent_path(name) is not None} for name in AGENT_MODULES
            },
        }
    )
    return report.model_dump(mode="json")


def _report_target() -> tuple[str, str] | None:
    """(server URL, token) for the report, or None when not signed in.

    A client that has not signed in has no identity to report under.
    """
    from client.auth import load_credentials

    try:
        credentials = load_credentials() or {}
    except ValueError:
        credentials = {}
    server_url = credentials.get("server_url")
    cli_token = credentials.get("cli_token")
    if server_url and cli_token:
        return server_url, cli_token
    return None


def update_state() -> UpdateState:
    return UpdateState.restore(read_update())


def _report_once(
    state: dict[str, Any], payload: dict[str, Any]
) -> ClientVersions | None:
    """Send this device's status to its server, if it has one. Never raises."""
    try:
        target = _report_target()
        if target is None:
            state.pop("update", None)
            state.pop("update_binding", None)
            return None
        server_url, token = target
        binding = update_binding(server_url, token)
        if state.get("update_binding") != binding:
            state.pop("update", None)
            state["update_binding"] = binding
        response = httpx.post(
            f"{server_url}/devices/status",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=REPORT_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except Exception as exc:
        state["last_report_status"] = "failed"
        status = (
            exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        )
        logger.warning(
            "device report failed (%s, status %s)", type(exc).__name__, status
        )
        return None
    state["last_report_at"] = int(time.time())
    state["last_report_status"] = "ok"
    if response.status_code == 204:
        return ClientVersions()
    try:
        return DeviceStatusResponse.model_validate_json(response.content).client
    except ValueError:
        logger.warning("invalid device status reply")
        return None


def _apply_update(
    state: dict[str, Any], versions: ClientVersions, installed: str
) -> bool:
    plan = UpdateState.restore(state.get("update"))
    now = int(time.time())
    managed = (
        os.environ.get("TOKENAGE_SUPERVISED") == "1"
        and not os.environ.get("TOKENAGE_ROOT")
        and client_root() == PACKAGE_ROOT
        and enabled()
    )
    state["update_pid"] = os.getpid() if managed else None
    if not plan.schedule(versions, installed, now, managed):
        state["update"] = plan.model_dump()
        return False

    # The login may have changed while the report was in flight.
    target = _report_target()
    if target is None or update_binding(*target) != state.get("update_binding"):
        state.pop("update", None)
        state.pop("update_binding", None)
        return False

    before = update.installed_snapshot()
    logger.info("starting client update to %s", plan.pending)
    plan.begin(now)
    state["update"] = plan.model_dump()
    _write_state(state)
    try:
        success = (
            update.update_client(
                version=plan.pending,
                from_service=True,
                service_target=target,
                on_failure=plan.record_failure,
            )
            == 0
        )
    except Exception as exc:
        plan.record_failure(f"update raised {type(exc).__name__}")
        success = False
    changed = update.installed_snapshot() != before
    plan.finish(success, int(time.time()))
    if success:
        logger.info("client update to %s succeeded", plan.last_target)
    else:
        logger.warning(
            "client update to %s failed (%s), retry after %s",
            plan.last_target,
            plan.last_failure,
            plan.due_at,
        )
    if changed:
        logger.info("exiting with %s for supervisor restart", os.EX_TEMPFAIL)
    else:
        logger.info("client snapshot unchanged, continuing without restart")
    state["update"] = plan.model_dump()
    return changed


def _refresh_providers(agents: dict[str, dict[str, Any]]) -> None:
    """Rewrite stale provider carriers of tracked agents wired to our collector:
    a changed base URL or ``report_base_url`` reaches new sessions without a
    setup. Writes only on a change, never builds, never raises."""
    try:
        expected = intended_endpoint()
        tracked = agents_to_track()
    except Exception:
        logger.exception("provider refresh skipped")
        return
    targets = agent_targets()
    for name in PROVIDER_CARRIERS:
        if name not in tracked or agents[name].get("status") != "ready":
            continue
        try:
            with wiring_lock():
                if AGENT_MODULES[name].refresh_provider(targets[name], expected):
                    logger.info("provider settings refreshed for %s", name)
        except Exception:
            logger.exception("provider refresh failed for %s", name)


def _reconcile_relay(*, stopping: bool = False) -> None:
    """Repair owned endpoints on every check, including after a port change."""
    from client.otlp_spool import _identity
    from client.relay import live_port

    identity = _identity()
    targets = agent_targets()
    if not identity:
        if stopping and any(Path(targets[name]).exists() for name in NATIVE_AGENTS):
            with wiring_lock():
                states = read_agent_states(None)
                for name in NATIVE_AGENTS:
                    if is_relay_endpoint(states[name]["configured_endpoint"]):
                        AGENT_MODULES[name].disable(targets[name], None)
        return
    server, token, _ = identity
    port = None if stopping else live_port()
    chosen = chosen_agents() if not stopping else None
    for name in NATIVE_AGENTS:
        if chosen is not None and name not in chosen:
            continue
        try:
            with wiring_lock():
                local = port is not None and not (
                    name in CODEX_AGENTS and codex_direct_marker(name).exists()
                )
                # Direct endpoints are eligible only after setup/login opted in.
                AGENT_MODULES[name].reconcile_endpoint(
                    targets[name],
                    server if local and relay_opt_in(name).exists() else None,
                    relay_endpoint(port) if local else server,
                    None if local else token,
                )
        except Exception as exc:
            logger.warning(
                "Endpoint update failed for %s (%s)", name, type(exc).__name__
            )


def _check_once(state: dict[str, Any]) -> bool:
    _reconcile_relay()
    payload = health_payload()
    _refresh_providers(payload["agents"])
    state["last_check_at"] = payload["collected_at"]
    versions = _report_once(state, payload)
    restart = versions is not None and _apply_update(
        state, versions, payload["client_version"]
    )
    try:
        _write_state(state)
    except OSError:
        if not restart:
            raise
        # The snapshot has already switched. A stale status file must not
        # leave the old process running and repeatedly installing the target.
        logger.warning("could not record client update result")
    agents = payload["agents"].values()
    logger.info(
        "device check: %s/%s agents configured, %s matching",
        sum(1 for agent in agents if agent["configured"]),
        len(agents),
        sum(1 for agent in agents if agent["endpoint_matches"] is True),
    )
    return restart


def run_foreground() -> int:
    log_path().parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(log_path()),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    # Signals only flip the flag; the loop below owns the shutdown.
    stop = False

    def _request_stop(signum, frame):  # noqa: ARG001
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    # Preserve the schedule across restarts even while the old pid is dead.
    previous = _read_state()
    state: dict[str, Any] = {
        "update": previous.get("update"),
        "update_binding": previous.get("update_binding"),
        "last_check_at": None,
        "last_report_at": None,
        "last_report_status": None,
    }
    print(f"tokenage client service running (pid {os.getpid()})")
    logger.info("client service started (pid %s)", os.getpid())
    # Never raises: a proxy that cannot bind is recorded as failed and the
    # service keeps reporting.
    from client.proxy.runtime import start_proxy
    from client.relay import start_relay

    proxy = start_proxy()
    relay = start_relay()

    from client.event_spool import start_drain

    event_stop = start_drain()

    from client.otlp_spool import start_drain as start_otlp_drain

    otlp_stop = start_otlp_drain()

    from client.retirement import start_cleanup

    cleanup_stop = None
    try:
        cleanup_stop = start_cleanup()
    except Exception:
        logger.exception("retired client state cleanup could not start")

    try:
        while not stop:
            try:
                if _check_once(state):
                    # Both supervisors relaunch the launcher on a failed exit.
                    # Returning here still drains the normal shutdown path.
                    return os.EX_TEMPFAIL
            except Exception:
                # A broken agent config must fail the check, never the daemon.
                logger.exception("device check failed")
            # Sleep in slices so a stop signal is honored within half a second.
            deadline = time.monotonic() + CHECK_INTERVAL_SECONDS
            while not stop and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    finally:
        event_stop.set()
        otlp_stop.set()
        if cleanup_stop is not None:
            cleanup_stop.set()
        if relay is not None:
            try:
                _reconcile_relay(stopping=True)
            finally:
                relay.stop()
        proxy.stop()
        logger.info("client service stopped (pid %s)", os.getpid())
    return 0


def run_status(*, as_json: bool) -> int:
    data = service_status()
    if as_json:
        print(json.dumps(data, separators=(",", ":"), sort_keys=True))
    elif data["running"]:
        print(f"tokenage client service running ({data['manager']})")
        if data.get("last_check_at"):
            stamp = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(data["last_check_at"])
            )
            print(f"  last check  {stamp}")
        if data.get("last_report_at"):
            stamp = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(data["last_report_at"])
            )
            print(f"  last report {stamp} ({data.get('last_report_status')})")
        elif data.get("last_report_status"):
            print(f"  last report {data['last_report_status']}")
        from client.proxy.runtime import proxy_line

        if line := proxy_line(data.get("proxy")):
            print(f"  proxy       {line}")
        print(f"  log         {data['log']}")
    elif data["manager"] is None:
        print("tokenage client service is not managed here; run `tokenage client run`")
    else:
        print("tokenage client service is not running")
    return 0 if data["running"] else 1
