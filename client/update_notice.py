"""Read the service's last recommendation without loading the service stack."""

from client.paths import credentials_path, read_object, tracker_home
from protocol.version import client_version, version_key


def read_update() -> dict:
    if not credentials_path().is_file():
        return {}
    try:
        state = read_object(tracker_home() / "run" / "client.json") or {}
    except ValueError:
        return {}
    plan = state.get("update")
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
