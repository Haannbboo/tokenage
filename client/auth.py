"""Sign-in, credentials, and sign-out for this machine.

Credentials live in ``$TOKENAGE_HOME/credentials.json`` with mode 0600.
The client stores separate CLI and ingestion tokens returned by the server,
plus a machine-scoped installation key (``installation_key`` file) that
registers this installation with the server across re-logins.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import socket
import sys
import threading
import webbrowser
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
import yaml

from client.paths import (
    client_commit,
    client_version,
    credentials_path,
    display_endpoint,
    installation_key_path,
    read_object,
)
from protocol import CURRENT_GENERATION


def load_credentials() -> dict[str, Any] | None:
    return read_object(credentials_path())


def save_private_object(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _credentials_lock():
    from client.agy_hooks import _lock

    path = credentials_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(_lock(path.with_suffix(".lock")), "r+"):
        yield path


def save_credentials(data: dict[str, Any]) -> None:
    with _credentials_lock() as path:
        save_private_object(path, data)


def clear_credentials(expected: dict[str, Any] | None = None) -> bool:
    """For logout, purge only the login whose revocation we attempted."""
    from client.otlp_spool import clear_spool

    with _credentials_lock() as path:
        if expected is not None:
            current = load_credentials() or {}
            if any(
                current.get(key) != expected.get(key)
                for key in ("server_url", "cli_token")
            ):
                return False
            # Also retry any failed purge on a subsequent signed-out logout.
            if not clear_spool():
                print(
                    "  warning   could not purge all spooled usage; it will retry",
                    file=sys.stderr,
                )
        if not path.exists():
            return False
        path.unlink()
        return True


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _write_private_text(path: Path, text: str) -> None:
    """Write 0600 text atomically, so a crash never leaves a partial file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def installation_key() -> str:
    """This machine's stable secret, preserved across re-logins.

    A missing, malformed, or non-UTF-8 file is regenerated, so a broken file can
    never wedge login — it only costs the machine its device history. Any other
    read error (permissions, a directory in the way) reaches the caller and fails
    the login rather than silently minting a second identity for this machine.
    """
    path = installation_key_path()
    try:
        key = path.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, UnicodeDecodeError):
        key = ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", key):
        key = secrets.token_urlsafe(32)
        _write_private_text(path, f"{key}\n")
    return key


def normalize_server_url(raw: str) -> str:
    """Reduce a user-supplied server URL to a bare origin, rejecting anything else."""
    try:
        parsed = urlparse(raw)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid server URL") from exc
    if (
        not host
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.scheme not in ("https", "http")
        or (parsed.scheme == "http" and host not in {"localhost", "127.0.0.1", "::1"})
    ):
        raise ValueError(
            "server URL must be an HTTPS origin (HTTP is allowed for localhost)"
        )
    authority = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    if port is not None and port != default_port:
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}"


def valid_logs_endpoint(raw: str) -> bool:
    try:
        parsed = urlparse(raw)
        _ = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.hostname
        and not parsed.username
        and not parsed.password
        and (
            parsed.scheme == "https"
            or (
                parsed.scheme == "http"
                and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
        and parsed.path.endswith("/v1/logs")
        and not parsed.query
        and not parsed.fragment
    )


def _device_name(raw: str | None) -> str:
    cleaned = "".join(char for char in (raw or "").strip() if char.isprintable())
    return cleaned[:64] or "cli-device"


def check_server(server: str) -> int:
    """Verify reachability and wire protocol before login or activation."""
    try:
        response = httpx.get(f"{server}/version", timeout=5)
        response.raise_for_status()
        data = response.json()
        minimum = int(data["protocol_min"])
        maximum = int(data["protocol_max"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        print(
            f"tokenage server unavailable or incompatible at {server}: {exc}",
            file=sys.stderr,
        )
        return 1
    if not minimum <= CURRENT_GENERATION <= maximum:
        print(
            "This tokenage version is incompatible with the dashboard. "
            "Ask its administrator to update it.",
            file=sys.stderr,
        )
        return 1
    return 0


def resolve_server(explicit: str | None) -> str | None:
    """--server, then the environment, then whatever we logged in to before."""
    raw = (
        explicit
        or os.environ.get("TOKENAGE_SERVER")
        or (load_credentials() or {}).get("server_url")
    )
    return str(raw) if raw else None


def stored_collector() -> str | None:
    """The collector recorded at login, or None for a login that predates it."""
    endpoint = (load_credentials() or {}).get("otlp_logs_endpoint")
    return endpoint if isinstance(endpoint, str) and endpoint else None


def remember_collector(
    endpoint: str, *, expected: dict[str, Any] | None = None
) -> str | None:
    """Cache discovery only for the login that requested it."""
    with _credentials_lock() as path:
        credentials = load_credentials()
        if credentials is None:
            return None
        if expected is not None and any(
            credentials.get(key) != expected.get(key)
            for key in ("server_url", "cli_token")
        ):
            return stored_collector()
        if credentials.get("otlp_logs_endpoint") != endpoint:
            credentials["otlp_logs_endpoint"] = endpoint
            save_private_object(path, credentials)
        return endpoint


def discover_collector() -> str | None:
    """The collector to wire agents at, from the server this machine signed in to.

    Ask the server first: the collector can move (it was its own port before it
    was mounted at /otlp on the API), and `tokenage update` re-runs setup to
    follow it. Remember the answer; fall back to the recorded one offline.
    """
    # The server the stored ingest token belongs to, never TOKENAGE_SERVER: the
    # token is wired into agents along with whatever endpoint this returns.
    credentials = load_credentials() or {}
    server = credentials.get("server_url")
    if not server:
        return stored_collector()
    try:
        response = httpx.get(f"{server}/version", timeout=5)
        response.raise_for_status()
        endpoint = response.json().get("otlp_logs_endpoint")
    except (httpx.HTTPError, ValueError, AttributeError):
        return stored_collector()
    if not isinstance(endpoint, str) or not valid_logs_endpoint(endpoint):
        return stored_collector()
    return remember_collector(endpoint, expected=credentials)


def login(
    server_arg: str | None, *, device_name_arg: str | None, no_browser: bool
) -> int:
    from client import prompts
    from client.setup import (
        AGENT_MODULES,
        agents_to_track,
        chosen_agents,
        finish_login_relay,
        installed_agents,
        save_chosen_agents,
        stop_untracked_agents,
        wire_agents,
    )

    try:
        raw_server = resolve_server(server_arg)
        if not raw_server:
            print("server URL required: use login --server URL", file=sys.stderr)
            return 2
        server = normalize_server_url(raw_server)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if check_server(server) != 0:
        return 1

    try:
        key = installation_key()
    except OSError as exc:
        print(f"tokenage: cannot store the installation key: {exc}", file=sys.stderr)
        return 1

    verifier, challenge = _pkce_pair()
    device_name = _device_name(device_name_arg or socket.gethostname())
    login_url = f"{server}/auth/cli/start?" + urlencode(
        {"code_challenge": challenge, "device_name": device_name}
    )
    print(f"Open this URL in your browser to continue login:\n  {login_url}")
    if not no_browser and not (
        os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY")
    ):
        webbrowser.open(login_url)

    body: dict[str, str] = {
        "code_verifier": verifier,
        "installation_key": key,
    }
    try:
        previous = load_credentials() or {}
    except ValueError:
        # A fresh login can replace corrupt credentials; there is no token to keep.
        previous = {}
    if previous.get("server_url") == server:
        ingest_token = previous.get("ingest_token")
        # Match src/auth/routes.py CliExchangeRequest.ingest_token validation
        # so a corrupt saved token cannot make every login fail with a 422.
        if isinstance(ingest_token, str) and re.fullmatch(
            r"[\x20-\x7E]{1,256}", ingest_token
        ):
            body["ingest_token"] = ingest_token
    # The server validates both fields strictly; a malformed one would fail the
    # exchange permanently, so an unrecognized value is simply not sent.
    version = client_version()
    if re.fullmatch(r"\d+\.\d+\.\d+", version):
        body["client_version"] = version
    commit = client_commit()
    if commit:
        body["client_commit"] = commit

    for attempt in range(3):
        try:
            raw_code = input("Paste the code shown in your browser: ")
        except EOFError:
            raw_code = ""
        if not raw_code.strip():
            print("no code entered; no credentials written", file=sys.stderr)
            return 1
        body["code"] = "".join(raw_code.split()).upper().replace("-", "")
        try:
            response = httpx.post(f"{server}/auth/cli/exchange", json=body, timeout=10)
        except httpx.HTTPError as exc:
            print(
                "login exchange could not be confirmed; your previous tokens may "
                f"no longer work. Run tokenage login again. Details: {exc}",
                file=sys.stderr,
            )
            return 1
        if response.status_code == 200:
            break
        if response.status_code == 400 and attempt < 2:
            print("invalid or expired code — paste it again", file=sys.stderr)
            continue
        # 400 after the last attempt, or a non-code rejection (422 on a
        # malformed exchange request) — show why rather than the bare code.
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        suffix = f": {detail}" if isinstance(detail, str) else ""
        print(f"login failed: HTTP {response.status_code}{suffix}", file=sys.stderr)
        return 1
    try:
        payload = response.json()
        user = payload["user"]
        token = payload["ingest_token"]
        endpoint = payload["otlp"]["logs_endpoint"]
        if not all(isinstance(value, str) and value for value in (token, endpoint)):
            raise ValueError("missing device credentials")
        if not valid_logs_endpoint(endpoint):
            raise ValueError("invalid OTLP endpoint")
        if not isinstance(user, dict) or not isinstance(user.get("email"), str):
            raise ValueError("missing user")
        if not isinstance(payload.get("cli_token"), str):
            raise ValueError("missing CLI token")
        save_credentials(
            {
                "server_url": server,
                "user_id": user.get("id"),
                "email": user["email"],
                "device_name": payload.get("device_name"),
                "device_id": payload.get("device_id"),
                "cli_token": payload["cli_token"],
                "ingest_token": token,
                "otlp_logs_endpoint": endpoint,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
    except (KeyError, TypeError, ValueError, OSError) as exc:
        print(
            "login could not use the new credentials. Your previous tokens may "
            f"no longer work; run tokenage login again. Details: {exc}",
            file=sys.stderr,
        )
        return 1

    print(f"Logged in as {user['email']} (device: {payload.get('device_name')})")
    print(f"Credentials saved to {credentials_path()}")
    print(f"Dashboard: {server}")
    detected = installed_agents()
    default = agents_to_track()
    chosen = default
    cancelled = False
    try:
        chosen = prompts.multiselect(
            "Agents to track (space to toggle, enter to confirm)",
            [(name, AGENT_MODULES[name].LABEL) for name in detected],
            default,
        )
    except KeyboardInterrupt:
        cancelled = True
        print(
            "\nKeeping current choice; run tokenage login again to choose.",
            file=sys.stderr,
        )
    # Enter keeps the offered default; without a saved list, later agents track too.
    if chosen != default:
        saved = chosen + [a for a in (chosen_agents() or []) if a not in detected]
        try:
            save_chosen_agents(saved)
        except (OSError, ValueError, yaml.YAMLError):
            print(
                "warning: agent choice not saved; using the persisted/default choice for wiring",
                file=sys.stderr,
            )
            chosen = default
    stop_untracked_agents(chosen, endpoint)
    wired = wire_agents(
        logs_endpoint=endpoint, token=token, agents=chosen, start_service=False
    )
    if wired:
        print("Wired agents: " + ", ".join(wired))
    elif not detected:
        print("No tracked agents detected; nothing to wire.")
    elif not chosen:
        print("No agents selected; nothing wired.")
    else:
        print(
            "Signed in, but no detected agents could be wired; run tokenage setup.",
            file=sys.stderr,
        )
        if not cancelled:
            return 1
    try:
        from client import service

        if service.start() != 0:
            print(
                "warning: the client service did not start; run tokenage client start",
                file=sys.stderr,
            )
        else:
            finish_login_relay(wired, endpoint)
    except Exception as exc:
        print(
            f"warning: client service setup failed ({type(exc).__name__})",
            file=sys.stderr,
        )
    return 0


_DEVICE_ID = re.compile(r"[A-Za-z0-9_-]+")
# Per-phase httpx bound (connect 3s, read/write 5s); _LOGOUT_DEADLINE caps the
# whole revocation, since a server trickling bytes never trips a phase timeout.
_LOGOUT_TIMEOUT = httpx.Timeout(5, connect=3)
_LOGOUT_DEADLINE = 10.0
_UNREACHABLE = "server unavailable or request timed out"
_REJECTED = "the server rejected the stored token"


def _valid_device_id(value: Any) -> bool:
    return isinstance(value, str) and _DEVICE_ID.fullmatch(value) is not None


def _current_device_id(response: httpx.Response) -> str | None:
    """The device the server says this CLI token belongs to, if exactly one."""
    if response.status_code != 200:
        return None
    try:
        devices = response.json().get("devices")
    except (AttributeError, ValueError):
        return None
    if not isinstance(devices, list):
        return None
    current = [
        device.get("id")
        for device in devices
        if isinstance(device, dict) and device.get("current") is True
    ]
    if len(current) == 1 and _valid_device_id(current[0]):
        return current[0]
    return None


def _revoke(server: str, request: dict[str, Any], device_id: Any) -> str | None:
    """Revoke this device; None on success, else why it is unconfirmed."""
    if not _valid_device_id(device_id):
        # Logins from before credentials stored device_id: ask the server.
        response = httpx.get(f"{server}/auth/devices", **request)
        if response.status_code == 401:
            return _REJECTED
        device_id = _current_device_id(response)
        if device_id is None:
            return "server did not identify this device"
    response = httpx.post(f"{server}/auth/devices/{device_id}/revoke", **request)
    if response.status_code in (200, 204):
        return None
    if response.status_code == 401:
        return _REJECTED
    return f"server returned HTTP {response.status_code}"


def _revocation_unconfirmed(reason: str) -> bool:
    print(
        f"  warning   device revocation could not be confirmed ({reason}); "
        "the server-side device may still be active. Revoke it in Settings → Devices.",
        file=sys.stderr,
    )
    return False


def _revoke_logout_device(credentials: dict[str, Any]) -> bool:
    """Best-effort revocation; never include credentials or server errors in output."""
    server = credentials.get("server_url")
    token = credentials.get("cli_token")
    device_id = credentials.get("device_id")
    if not (
        isinstance(server, str)
        and server
        and isinstance(token, str)
        and token
        and token.isascii()
        and token.isprintable()
    ):
        return _revocation_unconfirmed(
            "stored credentials lack a server URL or CLI token"
        )
    try:
        server = normalize_server_url(server)
    except ValueError:
        return _revocation_unconfirmed("stored server URL is invalid")
    request: dict[str, Any] = {
        "headers": {"Authorization": f"Bearer {token}"},
        "timeout": _LOGOUT_TIMEOUT,
        "follow_redirects": False,
    }
    outcome: list[str | None] = []

    def attempt() -> None:
        try:
            outcome.append(_revoke(server, request, device_id))
        except httpx.HTTPError:
            outcome.append(_UNREACHABLE)
        except Exception:
            # Exception text may carry the token or server data; never show it.
            outcome.append("unexpected error during revocation")

    # ponytail: daemon thread + join is the overall deadline; a request still
    # running after it is abandoned and dies with the process. Swap for an
    # async client with a cancel scope if logout ever runs in a long-lived process.
    thread = threading.Thread(target=attempt, daemon=True)
    thread.start()
    thread.join(_LOGOUT_DEADLINE)
    reason = outcome[0] if outcome else _UNREACHABLE
    return True if reason is None else _revocation_unconfirmed(reason)


def logout(*, keep_agents: bool) -> int:
    from client.setup import disable_agents

    credentials = load_credentials()
    previous = credentials or {}
    # Captured before the credentials go, so un-wiring knows which collector
    # these agent files were pointing at and leaves anyone else's alone.
    collector = previous.get("otlp_logs_endpoint")
    revoked = credentials is not None and _revoke_logout_device(credentials)
    if not clear_credentials(expected=previous):
        if load_credentials() is not None:
            print("Login changed. Keeping the current login.", file=sys.stderr)
        else:
            print("Not signed in; nothing to remove.", file=sys.stderr)
        return 1
    print(f"  removed   {credentials_path()}")
    if keep_agents:
        endpoint = (
            collector
            if isinstance(collector, str) and valid_logs_endpoint(collector)
            else None
        )
        print(
            "  warning   relay-wired agents drop usage until sign-in. Direct agents still point at the last configured collector"
            + (f" ({display_endpoint(endpoint)})" if endpoint else "")
            + (
                " and will be rejected"
                if revoked
                else " and may keep reporting until the device is revoked"
            ),
            file=sys.stderr,
        )
    else:
        outcome = disable_agents(
            expected_endpoint=collector if isinstance(collector, str) else None
        )
        if outcome.removed:
            print("  un-wired  " + ", ".join(outcome.removed))
        if outcome.failed:
            print(
                "Signed out, but agent cleanup failed: " + ", ".join(outcome.failed),
                file=sys.stderr,
            )
            return 1
    print(
        "Signed out. This device is revoked on the server."
        if revoked
        else "Signed out. The device stays listed in Settings → Devices until you remove it."
    )
    return 0
