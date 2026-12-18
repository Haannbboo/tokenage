"""Read the service's last recommendation without loading the service stack."""

import hashlib
import os
import time

from client.paths import credentials_path, read_object, tracker_home
from protocol.version import client_version, version_key

# The service runs the installer for at most this long (plus a short kill
# grace) without refreshing its report time.
INSTALL_TIMEOUT = 300


def update_binding(server: str, token: str) -> str:
    """Bind the plan to the reporting login without storing credentials."""
    return hashlib.sha256(f"{server}\n{token}".encode()).hexdigest()


def _automatic_active(state: dict) -> bool:
    from client.auto_update import enabled

    pid, reported = state.get("update_pid"), state.get("last_report_at")
    if not isinstance(pid, int) or pid <= 0 or not isinstance(reported, int):
        return False
    # Allow two missed one-minute reports plus a running install, but reject a
    # dead service immediately.
    if not 0 <= time.time() - reported <= 180 + INSTALL_TIMEOUT + 10 or not enabled():
        return False
    try:
        os.kill(pid, 0)
    except (OSError, OverflowError):
        return False
    return True


def read_update() -> dict:
    try:
        credentials = read_object(credentials_path()) or {}
        state = read_object(tracker_home() / "run" / "client.json") or {}
    except ValueError:
        return {}
    server, token = credentials.get("server_url"), credentials.get("cli_token")
    if (
        not server
        or not token
        or state.get("update_binding") != update_binding(server, token)
    ):
        return {}
    plan = state.get("update")
    if isinstance(plan, dict) and plan.get("pending") and not _automatic_active(state):
        plan.update(pending=None, due_at=None)
    return plan if isinstance(plan, dict) else {}


def notice(plan: dict, installed: str) -> str | None:
    if not client_version(installed):
        return None
    target = client_version(plan.get("recommended"))
    minimum = client_version(plan.get("min"))
    current = version_key(installed)
    suffix = ""
    if minimum and current < version_key(minimum):
        if not target or version_key(target) < version_key(minimum):
            target = minimum
        suffix = f" (required minimum {minimum})"
    elif not target or version_key(target) == current:
        return None
    elif target == plan.get("pending") and not (
        plan.get("last_result") == "failed" and target == plan.get("last_target")
    ):
        return None
    label = "switch to" if version_key(target) < current else "update available:"
    return f"{label} {target}, run `tokenage update --version {target}`{suffix}"
