"""Codex: the OTLP logs exporter in ``~/.codex/config.toml``."""

import json
import re
import sys
import tomllib
from copy import deepcopy
from pathlib import Path

from client.agents import (
    DONE,
    FAILED,
    SKIPPED,
)
from client.agents import (
    info as _info,
)
from client.agents import (
    write_private as _write_private,
)
from client.hooks import update_session_hooks
from client.paths import owned_endpoint
from client.provider import report_base_url
from protocol.provider import (
    _PRIVATE_SUFFIXES,
    CUSTOM,
    HOST_HEADER,
    LOCAL,
    PROVIDER_HEADER,
    base_url_host,
    ip_literal,
    is_private_host,
    resolve,
    valid_host,
    valid_provider,
)

LABEL = "Codex"


def resolve_provider(parsed: dict, report: bool) -> tuple[str, str | None]:
    """(provider, host) of the active ``model_provider``; never another
    provider's ``base_url``. With no declared provider (absent, not a
    string, blank, or exactly ``openai``) the host rule applies to
    ``openai_base_url``. Otherwise the provider is the declared name
    (built-ins such as oss/ollama included), whatever the base URL; a
    name that is itself an IP literal or ends in a private suffix is
    ``local``; the host goes out only while ``report`` is on and it is
    valid and not private."""
    active = parsed.get("model_provider")
    profiles = parsed.get("profiles")
    name = parsed.get("profile")
    profile = (
        profiles.get(name)
        if isinstance(profiles, dict) and isinstance(name, str)
        else None
    )
    if isinstance(profile, dict) and "model_provider" in profile:
        active = profile["model_provider"]  # The selected profile wins.
    if not isinstance(active, str) or not active.strip() or active == "openai":
        url = parsed.get("openai_base_url")
        return resolve("openai", url if isinstance(url, str) else None, report)
    declared = active.strip().lower()
    providers = parsed.get("model_providers")
    entry = providers.get(active) if isinstance(providers, dict) else None
    url = entry.get("base_url") if isinstance(entry, dict) else None
    if ip_literal(declared) or declared.endswith(_PRIVATE_SUFFIXES):
        return LOCAL, None
    provider = declared if valid_provider(declared) else CUSTOM
    host = base_url_host(url)
    if report and host is not None and valid_host(host) and not is_private_host(host):
        return provider, host
    return provider, None


def _provider_headers(parsed: dict, report: bool) -> dict[str, str]:
    provider, host = resolve_provider(parsed, report)
    return {PROVIDER_HEADER: provider, **({HOST_HEADER: host} if host else {})}


def update_existing_otel_config(
    content: str, endpoint: str, token: str | None = None, *, report: bool = True
) -> str:
    """Configure only the logs HTTP exporter, preserving other OTEL settings.

    ``report`` is the ``report_base_url`` switch: it only decides whether a
    public base-URL host header is sent, never the provider name.
    """
    parsed = tomllib.loads(content)
    otel = parsed.get("otel", {})
    if not isinstance(otel, dict):
        raise ValueError("unsupported Codex HTTP exporter layout; left unchanged")
    exporter = otel.get("exporter", {})
    if exporter == "none":
        exporter = {}
    if not isinstance(exporter, dict):
        raise ValueError("unsupported Codex HTTP exporter layout; left unchanged")
    http = exporter.get("otlp-http", {})
    http = deepcopy(http) if isinstance(http, dict) else {}
    http.update(endpoint=endpoint, protocol="json")
    headers = http.get("headers")
    headers = dict(headers) if isinstance(headers, dict) else {}
    if token:
        headers["x-tokenage-token"] = token
    else:
        headers.pop("x-tokenage-token", None)
    headers.pop(HOST_HEADER, None)
    headers.update(_provider_headers(parsed, report))
    if headers:
        http["headers"] = headers
    else:
        http.pop("headers", None)

    desired = deepcopy(parsed)
    desired_otel = desired.setdefault("otel", {"environment": "dev"})
    desired_exporter = deepcopy(exporter)
    desired_exporter["otlp-http"] = http
    desired_otel["exporter"] = desired_exporter
    new_content = _edit_otel_config(content, parsed, exporter, http)
    # Validate both syntax and preservation before the caller writes anything.
    try:
        if tomllib.loads(new_content) != desired:
            raise ValueError("configuration values changed unexpectedly")
    except ValueError as exc:
        raise ValueError(
            "unsupported Codex HTTP exporter layout; left unchanged"
        ) from exc
    return new_content


# TOML allows each component of a dotted table name to be quoted independently.
_HTTP_TABLE = r"[ \t]*\.[ \t]*".join(
    rf"""(?:{key}|"{key}"|'{key}')""" for key in ("otel", "exporter", "otlp-http")
)


def _edit_otel_config(content: str, parsed: dict, exporter: dict, http: dict) -> str:
    if "otel" not in parsed:
        return content.rstrip() + (
            '\n\n[otel]\nenvironment = "dev"\nexporter = '
            + _inline_toml({"otlp-http": http})
            + "\n"
        )
    if re.search(rf"(?m)^\[[ \t]*{_HTTP_TABLE}[ \t]*\]", content):
        return _write_http_keys(content, http)
    section = re.search(
        r"(?ms)^\[otel\][^\S\n]*(?:#[^\n]*)?(?:\n|\Z)(.*?)(?=^\[|\Z)",
        content,
    )
    if section and re.search(r"(?m)^\s*exporter\s*=", section.group(1)):
        return _write_http_keys(content, http)
    if not exporter and section:
        body = (
            section.group(1).rstrip()
            + "\nexporter = "
            + _inline_toml({"otlp-http": http})
            + "\n"
        )
        return content[: section.start(1)] + body + content[section.end(1) :]
    return (
        content.rstrip()
        + "\n\n[otel.exporter.otlp-http]\n"
        + "".join(f"{key} = {_inline_toml(value)}\n" for key, value in http.items())
    )


def _inline_toml(value) -> str:
    """Render the inline exporter values while preserving unrelated options."""
    if isinstance(value, dict):
        return (
            "{ "
            + ", ".join(
                f"{key if key in ('otlp-http', 'endpoint', 'protocol', 'headers') else json.dumps(key)} = {_inline_toml(item)}"
                for key, item in value.items()
            )
            + " }"
        )
    if isinstance(value, list):
        return "[" + ", ".join(_inline_toml(item) for item in value) + "]"
    if isinstance(value, (str, bool, int, float)):
        return json.dumps(value, ensure_ascii=False)
    return value.isoformat()


def _write_http_keys(content: str, http: dict) -> str:
    """Edit only the HTTP exporter in the two shapes emitted by this script."""
    # The parsed headers are rendered inline below. Remove their old table so
    # TOML does not declare the same headers twice.
    content = re.sub(
        rf"""(?ms)^\[[ \t]*{_HTTP_TABLE}[ \t]*\.[ \t]*(?:headers|"headers"|'headers')[ \t]*"""
        r"(?:\.[^\]]+)?\]"
        r"[^\S\n]*(?:#[^\n]*)?(?:\n|\Z).*?(?=^\[|\Z)",
        "",
        content,
    )
    section = re.search(
        rf"(?ms)(^\[[ \t]*{_HTTP_TABLE}[ \t]*\][^\S\n]*(?:#[^\n]*)?(?:\n|\Z))"
        r"(.*?)(?=^\[|\Z)",
        content,
    )
    if section:
        body = section.group(2)
        body = re.sub(r"(?m)^\s*(endpoint|protocol|headers)\s*=.*\n?", "", body)
        body = (
            body.rstrip()
            + "\n"
            + "".join(
                f"{key} = {_inline_toml(http[key])}\n"
                for key in ("endpoint", "protocol", "headers")
                if key in http
            )
        )
        return content[: section.start(2)] + body + content[section.end(2) :]
    section = re.search(
        r"(?ms)^\[otel\][^\S\n]*(?:#[^\n]*)?(?:\n|\Z)(.*?)(?=^\[|\Z)",
        content,
    )
    if section:
        body = section.group(1)
        exporter = tomllib.loads(content)["otel"].get("exporter")
        exporter = exporter if isinstance(exporter, dict) else {}
        exporter["otlp-http"] = http
        body = re.sub(
            r"(?m)^\s*exporter\s*=.*$",
            lambda _: "exporter = " + _inline_toml(exporter),
            body,
            count=1,
        )
        return content[: section.start(1)] + body + content[section.end(1) :]
    raise ValueError("unsupported Codex HTTP exporter layout; left unchanged")


def update_session_hook(content: str, *, remove: bool = False) -> str:
    """Merge one owned command, preserving all other hook/config values."""
    parsed = tomllib.loads(content)
    desired = deepcopy(parsed)
    if not update_session_hooks(desired, "codex", remove=remove):
        return content
    hooks = desired.get("hooks", {})
    # Rewrite only the hooks table; the parse comparison below guards every
    # unrelated value. Existing matchers/handlers remain in their original order.
    cleaned = re.sub(
        r"(?ms)^\[\[?hooks(?:\.[^\]]*)?\]\]?[^\S\n]*(?:#[^\n]*)?(?:\n|\Z).*?(?=^\[|\Z)",
        "",
        content,
    )
    # A root inline hooks value can span lines. Parse candidates to find its
    # exact end rather than treating a closing brace inside a string as syntax.
    match = re.search(r"(?m)^hooks\s*=", cleaned)
    if match:
        tail = cleaned[match.start() :].splitlines(keepends=True)
        for count in range(1, len(tail) + 1):
            candidate = "".join(tail[:count])
            try:
                value = tomllib.loads(candidate)
            except tomllib.TOMLDecodeError:
                continue
            if set(value) == {"hooks"} and value["hooks"] == parsed.get("hooks"):
                cleaned = (
                    cleaned[: match.start()] + cleaned[match.start() + len(candidate) :]
                )
                break
    updated = (
        cleaned.rstrip()
        + ("\n\n[hooks]\n" if hooks else "\n")
        + "".join(
            f"{json.dumps(event)} = {_inline_toml(groups)}\n"
            for event, groups in hooks.items()
        )
    )
    if tomllib.loads(updated) != desired:
        raise ValueError("unsupported hooks layout")
    return updated


def _remove_http_exporter(content: str, exporter) -> str:
    section = re.search(
        r"(?ms)^\[otel\][^\S\n]*(?:#[^\n]*)?(?:\n|\Z)(.*?)(?=^\[|\Z)",
        content,
    )
    if section and re.search(r"(?m)^\s*exporter\s*=", section.group(1)):
        body = re.sub(
            r"(?m)^\s*exporter\s*=.*$",
            lambda _: "exporter = " + _inline_toml(exporter),
            section.group(1),
            count=1,
        )
        return content[: section.start(1)] + body + content[section.end(1) :]
    # Remove only the HTTP exporter and its own header subtables.
    cleaned = re.sub(
        r"(?ms)^\[otel\.exporter\.otlp-http(?:\.[^\]]+)?\]"
        r"[^\S\n]*(?:#[^\n]*)?(?:\n|\Z).*?(?=^\[|\Z)",
        "",
        content,
    )
    if exporter == "none":
        cleaned = re.sub(
            r"(?ms)^\[otel\.exporter\][^\S\n]*(?:#[^\n]*)?(?:\n|\Z).*?(?=^\[|\Z)",
            "",
            cleaned,
        )
        section = re.search(
            r"(?ms)^\[otel\][^\S\n]*(?:#[^\n]*)?(?:\n|\Z)(.*?)(?=^\[|\Z)",
            cleaned,
        )
        if not section:
            return cleaned.rstrip() + '\n\n[otel]\nexporter = "none"\n'
        body = section.group(1).rstrip() + '\nexporter = "none"\n'
        cleaned = cleaned[: section.start(1)] + body + cleaned[section.end(1) :]
    return cleaned


def _disable(config_path: Path, expected_endpoint: str | None) -> int:
    if not config_path.exists():
        _info(f"No Codex config at {config_path}")
        return SKIPPED
    content = config_path.read_text(encoding="utf-8")
    try:
        parsed = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        print("invalid Codex TOML configuration; left unchanged", file=sys.stderr)
        return FAILED
    try:
        unhooked = update_session_hook(content, remove=True)
    except (ValueError, TypeError, AttributeError):
        _info("Codex SessionStart hook removal skipped: unsupported hooks layout")
        unhooked = content
    if unhooked != content:
        _write_private(config_path, unhooked)
        content = unhooked
        parsed = tomllib.loads(content)
        hook_removed = True
    else:
        hook_removed = False
    http = _http_exporter(parsed)
    if not http.get("endpoint"):
        _info(f"No tokenage telemetry in {config_path}")
        return DONE if hook_removed else SKIPPED
    if not owned_endpoint(http["endpoint"], expected_endpoint):
        note = (
            "collector unknown"
            if not expected_endpoint
            else "points at another collector; left alone"
        )
        print(f"Codex telemetry: {note}", file=sys.stderr)
        return DONE if hook_removed else SKIPPED
    desired = deepcopy(parsed)
    remaining = desired["otel"]["exporter"]
    remaining.pop("otlp-http")
    if not remaining:
        desired["otel"]["exporter"] = "none"
    try:
        new_content = _remove_http_exporter(content, desired["otel"]["exporter"])
        # Refuse a text edit that changes any unrelated TOML value.
        if tomllib.loads(new_content) != desired:
            raise ValueError("unsupported Codex HTTP exporter layout; left unchanged")
    except (ValueError, TypeError, AttributeError) as exc:
        print(str(exc), file=sys.stderr)
        return FAILED
    _write_private(config_path, new_content)
    _info(f"Codex OTLP telemetry removed from {config_path}")
    return DONE


def configure(target: str | Path, logs_endpoint: str, token: str | None = None) -> int:
    config_path = Path(target).expanduser()
    if not config_path.parent.exists():
        print(
            f"WARNING: {config_path.parent} does not exist; skipping Codex configuration",
            file=sys.stderr,
        )
        return SKIPPED
    try:
        content = (
            config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        )
        try:
            new_content = update_existing_otel_config(
                content, logs_endpoint, token, report=report_base_url()
            )
        except (ValueError, TypeError, AttributeError):
            print(
                "unsupported Codex HTTP exporter layout; left unchanged",
                file=sys.stderr,
            )
            return FAILED
        hook_installed = True
        try:
            new_content = update_session_hook(new_content)
        except (ValueError, TypeError, AttributeError):
            hook_installed = False
            _info("Codex SessionStart hook skipped: unsupported hooks layout")
        if new_content != content:
            _write_private(config_path, new_content)
            _info(f"Codex OTLP telemetry updated in {config_path}")
        else:
            _info(f"Codex OTLP telemetry already up-to-date in {config_path}")
    except (OSError, UnicodeError):
        print("cannot update Codex configuration; left unchanged", file=sys.stderr)
        return FAILED
    if hook_installed:
        _info(
            "Codex: open /hooks and review/trust the tokenage SessionStart hook once."
        )
    return DONE


def _http_exporter(parsed: dict) -> dict:
    otel = parsed.get("otel")
    exporter = otel.get("exporter") if isinstance(otel, dict) else None
    http = exporter.get("otlp-http") if isinstance(exporter, dict) else None
    return http if isinstance(http, dict) else {}


def reconcile_endpoint(
    target: str, server: str | None, endpoint: str, token: str | None
) -> bool:
    """Return whether the requested endpoint is in place."""
    path = Path(target)
    if not path.exists():
        return False
    content = path.read_text(encoding="utf-8")
    http = _http_exporter(tomllib.loads(content))
    current = http.get("endpoint")
    if not owned_endpoint(current, server):
        return False
    headers = http.get("headers") or {}
    if current == endpoint and headers.get("x-tokenage-token") == token:
        return True
    _write_private(
        path,
        update_existing_otel_config(content, endpoint, token, report=report_base_url()),
    )
    return True


def refresh_provider(target: str | Path, expected_endpoint: str | None) -> bool:
    """Rewrite the provider headers when they went stale, and only while the
    HTTP exporter points at our server or relay. True when the file was written."""
    config_path = Path(target).expanduser()
    content = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    http = _http_exporter(parsed)
    if not owned_endpoint(http.get("endpoint"), expected_endpoint):
        return False
    headers = http.get("headers")
    headers = headers if isinstance(headers, dict) else {}
    report = report_base_url()
    desired = _provider_headers(parsed, report)
    if all(
        headers.get(key) == desired.get(key) for key in (PROVIDER_HEADER, HOST_HEADER)
    ):
        return False
    token = headers.get("x-tokenage-token")
    new_content = update_existing_otel_config(
        content,
        http["endpoint"],
        token if isinstance(token, str) else None,
        report=report,
    )
    if new_content == content:
        return False
    _write_private(config_path, new_content)
    return True


def disable(target: str | Path, expected_endpoint: str | None) -> int:
    try:
        return _disable(Path(target).expanduser(), expected_endpoint)
    except (OSError, UnicodeError):
        print("cannot update Codex configuration; left unchanged", file=sys.stderr)
        return FAILED
