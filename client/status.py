"""``tokenage status`` — the device status report the service sends, plus sign-in.

Reads state only. Creates no files and works on a machine with no credentials.
The server's service view is ``tokenage server status``.
"""

from __future__ import annotations

import json
from typing import Any

from client.paths import display_endpoint, is_relay_endpoint, relay_port
from client.setup import CODEX_AGENTS, codex_direct_marker, proxy_notice

_LABEL_WIDTH = 12


def collect() -> dict[str, Any]:
    """The device status report the service sends, plus the local sign-in."""
    from client.auth import load_credentials
    from client.auto_update import enabled
    from client.service import health_payload, update_state
    from client.update_notice import notice

    credentials = load_credentials() or {}
    signed_in = bool(credentials.get("cli_token") or credentials.get("server_url"))
    account: dict[str, Any] = {
        "signed_in": signed_in,
        "email": credentials.get("email"),
        "server_url": display_endpoint(credentials.get("server_url")),
    }
    if credentials.get("device_name"):
        account["device_name"] = credentials["device_name"]
    from client.relay import live_port

    port = live_port()
    relay = {"port": port or relay_port(), "state": "running" if port else "stopped"}
    data = {**health_payload(), "account": account, "proxy": _proxy()}
    if not enabled():
        data["auto_update"] = False
    plan = update_state()
    if signed_in and (plan.recommended or plan.min or plan.last_result == "failed"):
        data["update"] = {
            **plan.model_dump(),
            "notice": notice(plan.model_dump(), data["client_version"]),
        }
    if relay["state"] == "running" or any(
        is_relay_endpoint(agent["configured_endpoint"])
        for agent in data["agents"].values()
    ):
        data["relay"] = relay
    for name in CODEX_AGENTS:
        if (
            data["detected"][name]["found"]
            and data["agents"][name]["status"] == "ready"
            and not is_relay_endpoint(data["agents"][name]["configured_endpoint"])
            and codex_direct_marker(name).exists()
        ):
            data[f"{name}_notice"] = proxy_notice(name)
    return data


def _proxy() -> dict[str, Any] | None:
    from client.proxy.runtime import live_proxy_state

    return live_proxy_state()


def _agents(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "status": agent.get("status"),
            "detected": data["detected"][name]["found"],
            "configured": agent["configured"],
            "endpoint_matches": agent["endpoint_matches"],
            "endpoint": agent["configured_endpoint"],
        }
        for name, agent in data["agents"].items()
    ]


def is_healthy(data: dict[str, Any]) -> bool:
    """Exit code is 1 when a detected agent points at the wrong collector."""
    return not any(
        agent["detected"]
        and agent["status"] != "not_tracked"
        and agent["endpoint_matches"] is False
        for agent in _agents(data)
    )


def _fix_hint(data: dict[str, Any]) -> str | None:
    if not data["account"]["signed_in"]:
        return "run tokenage login --server <url>"
    broken = [
        agent["status"]
        for agent in _agents(data)
        if agent["detected"]
        and agent["status"] != "not_tracked"
        and agent["endpoint_matches"] is not True
    ]
    if broken and all(status == "unsupported" for status in broken):
        return "run tokenage update"  # setup cannot fix a schema mismatch.
    if broken and all(status == "plugin_disabled" for status in broken):
        return "run `mcode plugin enable tokenage`"  # Nor mcode's own switch.
    return "run tokenage setup" if broken else None


def render(data: dict[str, Any]) -> str:
    lines: list[str] = []
    head = f"tokenage {data['client_version']}"
    commit = data["client_commit"]
    if commit:
        head += f" (client {commit[:7]})"
    lines.append(head)

    def row(label: str, value: str) -> None:
        lines.append(f"  {label:<{_LABEL_WIDTH}}{value}")

    if data.get("auto_update") is False:
        lines.append("  automatic updates are off")
    if plan := data.get("update"):
        row("recommended", plan["recommended"] or "unset")
        if plan["min"]:
            row("minimum", plan["min"])
        row(
            "update",
            f"pending {plan['pending']}" if plan["pending"] else "none pending",
        )
        if plan["pending"] and plan["due_at"]:
            from datetime import datetime

            row(
                "due after",
                datetime.fromtimestamp(plan["due_at"]).isoformat(timespec="minutes"),
            )
        if plan["last_result"] in {"failed", "started"}:
            reason = plan.get("last_failure")
            detail = f" ({reason})" if reason else ""
            row("last update", f"{plan['last_target']} {plan['last_result']}{detail}")
        if plan["notice"]:
            lines.append(f"  {plan['notice']}")

    account = data["account"]
    if account["signed_in"]:
        row(
            "account",
            f"signed in as {account.get('email') or 'unknown'} → {account.get('server_url')}",
        )
        if account.get("device_name"):
            row("device", account["device_name"])
    else:
        row("account", "not signed in")

    detected = [agent for agent in _agents(data) if agent["detected"]]
    ready = [agent for agent in detected if agent["endpoint_matches"] is True]
    unknown = [
        agent
        for agent in detected
        if agent["endpoint_matches"] is None and agent["status"] != "not_tracked"
    ]
    wrong = [agent for agent in detected if agent["endpoint_matches"] is False]
    untracked = [
        agent["name"] for agent in detected if agent["status"] == "not_tracked"
    ]
    agent_details = []
    if not detected:
        agent_details.append("none detected")
    elif not ready and not unknown:
        agent_details.append("none wired")
    elif ready:
        by_endpoint: dict[str, list[str]] = {}
        for agent in ready:
            by_endpoint.setdefault(agent.get("endpoint") or "", []).append(
                agent["name"]
            )
        for endpoint, names in by_endpoint.items():
            agent_details.append(", ".join(names) + f" → {endpoint}")
    # Configured, but this machine does not know which collector to compare
    # against — it signed in before its server published one.
    if unknown:
        agent_details.append(
            ", ".join(agent["name"] for agent in unknown)
            + f" → {unknown[0].get('endpoint') or '?'} (target unknown)",
        )
    if wrong:
        for agent in wrong:
            detail = (
                "installed, but this version keeps usage where tokenage cannot "
                "read it; update tokenage"
                if agent["status"] == "unsupported"
                else "plugin disabled in MiniMax Code; run `mcode plugin enable "
                "tokenage`"
                if agent["status"] == "plugin_disabled"
                else f"→ {agent['endpoint']} (wrong collector)"
                if agent["configured"]
                else "needs configuration; run setup to check the file"
            )
            agent_details.append(f"{agent['name']} {detail}")
    if untracked:
        agent_details.append(
            ", ".join(untracked) + " not tracked; run tokenage login to choose agents"
        )
    for index, detail in enumerate(agent_details):
        row("agents" if index == 0 else "", detail)

    from client.proxy.runtime import proxy_line

    if relay := data.get("relay"):
        row("relay", f"{relay['state']} on 127.0.0.1:{relay['port']}")
    for name in CODEX_AGENTS:
        if notice := data.get(f"{name}_notice"):
            row(name, notice)
    if line := proxy_line(data.get("proxy")):
        row("proxy", line)

    hint = _fix_hint(data)
    if hint:
        row("fix", hint)
    return "\n".join(lines) + "\n"


def run_status(*, as_json: bool) -> int:
    data = collect()
    if as_json:
        print(json.dumps(data, separators=(",", ":"), sort_keys=False))
    else:
        print(render(data), end="")
    return 0 if is_healthy(data) else 1
