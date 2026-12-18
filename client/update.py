"""``tokenage update`` — update the client.

The client is a source snapshot under ``$TOKENAGE_HOME/versions``, so it updates
by asking its server for the installer and letting that install a new snapshot.
Updating the server clone is ``tokenage server update``.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, build_opener, urlopen

from client import prompts
from client.paths import client_commit, client_root, client_version, tracker_home
from client.update_notice import INSTALL_TIMEOUT, update_binding
from protocol.version import client_version as valid_version
from protocol.version import version_key

logger = logging.getLogger(__name__)
INSTALLER_PATH = "/install.sh"
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


class _ClientVersionError(ValueError):
    """A local release-selection error safe to show to the user."""


def _installed_client_version() -> str:
    """Read the active snapshot, even when running from another checkout."""
    root = client_root()
    if root:
        try:
            return (root / "client/VERSION").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            pass
    return client_version()


def _installed_client_commit() -> str | None:
    """Read the active snapshot's commit, matching _installed_client_version."""
    root = client_root()
    if root:
        try:
            value = (root / "client/COMMIT").read_text(encoding="utf-8").strip().lower()
        except (OSError, UnicodeError):
            return None
        return value if _COMMIT_RE.fullmatch(value) else None
    return client_commit()


def installed_snapshot() -> tuple[str, str | None]:
    return _installed_client_version(), _installed_client_commit()


class _HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError("insecure redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _installer_source(installer: Path) -> tuple[str, str]:
    """Read the GitHub repository and branch the installer installs from."""
    script = installer.read_text(encoding="utf-8")
    repository = re.search(
        r"^REPOSITORY=([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$", script, re.M
    )
    branch = re.search(r"^BRANCH=\$\{TOKENAGE_BRANCH:-([^}\s]+)\}$", script, re.M)
    if repository is None or branch is None:
        raise ValueError("invalid installer source")
    return repository[1], os.environ.get("TOKENAGE_BRANCH") or branch[1]


def _resolve_target(
    repository: str, branch: str, pin: str | None = None, *, https_only: bool = False
) -> tuple[str, str]:
    """Find the commit and client version the installer would install."""
    fetch = build_opener(_HTTPSRedirect()).open if https_only else urlopen
    sha = pin
    if sha is None:
        with fetch(
            f"https://api.github.com/repos/{repository}/commits/{quote(branch, safe='/' if branch.startswith('refs/tags/') else '')}",
            timeout=5,
        ) as response:
            sha = json.load(response)["sha"]
    if not isinstance(sha, str) or not _COMMIT_RE.fullmatch(sha):
        raise ValueError("invalid source commit")
    with fetch(
        f"https://raw.githubusercontent.com/{repository}/{sha}/client/VERSION",
        timeout=5,
    ) as response:
        version = response.read(128).decode("utf-8").strip()
    if not valid_version(version):
        raise ValueError("invalid client version")
    return version, sha


def _list_versions(repository: str) -> list[str]:
    """Read client refs in one request, capped at one response (no page loop).

    GitHub's matching-refs endpoint returns all matches and has no pagination
    parameters. Unlike /tags, it excludes server releases at the API boundary.
    """
    with urlopen(
        f"https://api.github.com/repos/{repository}/git/matching-refs/tags/client-v",
        timeout=5,
    ) as response:
        tags = json.load(response)
    if not isinstance(tags, list):
        raise ValueError("invalid tag response")
    versions = set()
    for tag in tags:
        name = tag["ref"]
        if not isinstance(name, str):
            raise ValueError("invalid tag ref")
        if not name.startswith("refs/tags/client-v"):
            continue
        version = name[len("refs/tags/client-v") :]
        if valid_version(version):
            versions.add(version)
    return sorted(versions, key=version_key, reverse=True)


def _failure_reason(exc: Exception) -> str:
    """Turn a resolve error into a short reason (offline, TLS, rate limit, 404)."""
    if isinstance(exc, _ClientVersionError):
        return str(exc)
    if isinstance(exc, HTTPError):
        if exc.code == 429 or (
            exc.code == 403
            and exc.headers is not None
            and exc.headers.get("x-ratelimit-remaining") == "0"
        ):
            return f"GitHub rate limit (HTTP {exc.code})"
        if exc.code == 404:
            return "not found (HTTP 404)"
        return f"HTTP {exc.code}"
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ssl.SSLError):
        return "TLS certificate failure"
    if isinstance(exc, (OSError, URLError)):
        return "offline/DNS or network failure"
    return "invalid response"


def _bin_dir() -> Path:
    return Path(os.environ.get("TOKENAGE_BIN_DIR", "~/.local/bin")).expanduser()


def _run(command: list[str], env: dict[str, str] | None = None) -> int:
    return subprocess.run(command, env=env).returncode


def _run_bounded(
    command: list[str], timeout: int, env: dict[str, str] | None = None
) -> int:
    # Stop the installer and its children together so a timed-out download
    # cannot finish and switch snapshots after we have recorded a failure.
    with subprocess.Popen(
        command, env=env, start_new_session=True, stdin=subprocess.DEVNULL
    ) as proc:
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                # Give install.sh time to remove its staging directory.
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            logger.warning("client update timed out after %s seconds", timeout)
            print("tokenage: client update timed out.", file=sys.stderr)
            return 1


def update_client(
    target_commit: str | None = None,
    *,
    check: bool = False,
    dry_run: bool = False,
    version: str | None = None,
    list_versions: bool = False,
    from_service: bool = False,
    service_target: tuple[str, str] | None = None,
    on_failure: Callable[[str], None] = logger.warning,
) -> int:
    """Install the newest client snapshot without starting a new login."""
    from client.auth import load_credentials, normalize_server_url

    if (from_service or version is not None) and not valid_version(version):
        print(
            "tokenage: invalid client version; expected MAJOR.MINOR.PATCH.",
            file=sys.stderr,
        )
        return 1

    if from_service:
        if not service_target:
            on_failure("missing update login")
            return 1
        raw: str | None = service_target[0]
    else:
        raw = (load_credentials() or {}).get("server_url")
    try:
        server_url = normalize_server_url(raw) if isinstance(raw, str) and raw else None
    except ValueError:
        server_url = None
    if not server_url:
        if from_service:
            on_failure("missing or invalid server URL")
        print(
            "tokenage: cannot update the client without a server; run "
            "tokenage login --server <url> first.",
            file=sys.stderr,
        )
        return 1
    with tempfile.TemporaryDirectory(prefix="tokenage-update-") as work:
        installer = Path(work) / "install.sh"
        curl = shutil.which("curl")
        if curl is None:
            if from_service:
                on_failure("curl not found")
            print("tokenage: curl is required to update the client.", file=sys.stderr)
            return 1
        if from_service:
            root = client_root()
            if not root:
                on_failure("no installed client snapshot")
                print("tokenage: no installed client snapshot.", file=sys.stderr)
                return 1
            return _update_from_installer(
                root / "install.sh",
                str(server_url),
                None,
                False,
                False,
                version=version,
                service_download=(curl, installer),
                service_target=service_target,
                on_failure=on_failure,
            )
        if _run([curl, "-fsSL", f"{server_url}{INSTALLER_PATH}", "-o", str(installer)]):
            print(
                f"tokenage: could not download the installer from {server_url}.",
                file=sys.stderr,
            )
            return 1
        return _update_from_installer(
            installer,
            str(server_url),
            target_commit,
            check,
            dry_run,
            version=version,
            list_versions=list_versions,
        )


def _update_from_installer(
    installer: Path,
    server_url: str,
    target_commit: str | None,
    check: bool,
    dry_run: bool,
    *,
    version: str | None = None,
    list_versions: bool = False,
    service_download: tuple[str, Path] | None = None,
    service_target: tuple[str, str] | None = None,
    on_failure: Callable[[str], None] = logger.warning,
) -> int:
    """Show installed vs latest, then install exactly that commit unless already current."""
    if list_versions:
        try:
            repository, _ = _installer_source(installer)
            versions = _list_versions(repository)
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            print(
                f"tokenage: could not list client versions: {_failure_reason(exc)}.",
                file=sys.stderr,
            )
            return 1
        installed = _installed_client_version()
        options = [(v, f"client-v{v}") for v in versions]
        if not versions:
            print("  No client releases found.")
            return 0
        if not prompts.interactive() or check:
            for value, label in options:
                marker = " (installed)" if value == installed else ""
                print(f"  {label}{marker}")
            return 0
        try:
            version = prompts.select(
                "Client version to install",
                options,
                default=installed if installed in versions else versions[0],
            )
        except KeyboardInterrupt:
            print("tokenage: cancelled.", file=sys.stderr)
            return 130
    user_pin = os.environ.get("TOKENAGE_INSTALL_COMMIT") or None
    if version is not None:
        target_commit = None
        user_pin = None
    if user_pin is not None:
        if not _COMMIT_RE.fullmatch(user_pin):
            print(
                "tokenage: invalid TOKENAGE_INSTALL_COMMIT; expected 40 lowercase hex characters.",
                file=sys.stderr,
            )
            return 1
        target_commit = user_pin
    branch = os.environ.get("TOKENAGE_BRANCH") or "the installer branch"
    target_version = "unknown"
    try:
        repository, branch = _installer_source(installer)
        if version is not None:
            branch = f"refs/tags/client-v{version}"
        target_version, target_commit = _resolve_target(
            repository, branch, target_commit, https_only=bool(service_download)
        )
        if version is not None and target_version != version:
            raise _ClientVersionError("client tag does not match its VERSION")
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
        if version is not None:
            reason = (
                f"client version {version} not found"
                if isinstance(exc, HTTPError) and exc.code in {404, 422}
                else f"could not resolve client version {version}: {_failure_reason(exc)}"
            )
            if service_download:
                on_failure(reason)
            print(f"tokenage: {reason}.", file=sys.stderr)
            return 1
        print(
            f"  tokenage: could not resolve the latest version: {_failure_reason(exc)}.",
            file=sys.stderr,
        )
        if check:
            return 1
    else:
        label = "Selected client" if version is not None else "Latest client  "
        print(f"  {label}   {target_version}  (commit {target_commit[:7]})")
        installed_version = _installed_client_version()
        if (
            version is None
            and valid_version(installed_version)
            and version_key(installed_version) > version_key(target_version)
        ):
            print(f"  Installed client is newer than {branch}; not downgrading")
            return 0
        installed_commit = _installed_client_commit()
        if version is None and installed_commit == target_commit:
            print("  Client already up to date.")
            return 0
        if check:
            print(
                "  Selected client available."
                if version is not None
                else "  Client update available."
            )
            return 0
        if version is not None:
            print(
                f"  Switching client {installed_version} → {target_version}", flush=True
            )
    if dry_run:
        sha = target_commit[:7] if target_commit else "unknown"
        print(
            f"  Would install client {target_version} (commit {sha}) using the installer from {server_url}"
        )
        return 0
    if service_download:
        curl, installer = service_download
        url = (
            f"https://raw.githubusercontent.com/{repository}/{target_commit}/install.sh"
        )
        if _run_bounded(
            [
                curl,
                "-q",
                "-fsSL",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--max-time",
                "30",
                url,
                "-o",
                str(installer),
            ],
            35,
        ):
            on_failure("pinned GitHub installer download failed")
            print(
                "tokenage: could not download the pinned GitHub installer.",
                file=sys.stderr,
            )
            return 1
        if (
            "TOKENAGE_SERVICE_UPDATE" not in installer.read_text()
            or _installer_source(installer)[0] != repository
        ):
            on_failure("incompatible pinned installer")
            print(
                "tokenage: pinned installer lacks service support or uses another repository.",
                file=sys.stderr,
            )
            return 1
    print("  ▶ Updating client", flush=True)
    installer.chmod(0o700)
    env = os.environ.copy()
    env["TOKENAGE_SERVER"] = str(server_url)
    env["TOKENAGE_BIN_DIR"] = str(_bin_dir())
    env["TOKENAGE_SKIP_LOGIN"] = "1"
    if service_download:
        env["TOKENAGE_SERVICE_UPDATE"] = "1"
    env.pop("TOKENAGE_CLIENT_VERSION", None)
    if target_commit is not None and user_pin is None:
        env["TOKENAGE_INSTALL_COMMIT"] = target_commit
    command = ["sh", str(installer)]
    home = tracker_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / "update.lock").open("a") as lock:
        if service_download:
            # A manual installer may be waiting for this service to restart.
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                on_failure("another client update is running")
                return 1
            active = _installed_client_version()
            if not valid_version(active) or version_key(active) > version_key(
                target_version
            ):
                on_failure("active client version is unknown or newer than target")
                return 1
            from client.auth import load_credentials

            current = load_credentials() or {}
            if (
                not service_target
                or (current.get("server_url"), current.get("cli_token"))
                != service_target
            ):
                on_failure("login changed before install")
                return 1
            env["TOKENAGE_UPDATE_BINDING"] = update_binding(*service_target)
            result = _run_bounded(command, INSTALL_TIMEOUT, env)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = _run(command, env=env)
    if result:
        if service_download:
            on_failure(f"client installer exited with status {result}")
        print("tokenage: client update failed.", file=sys.stderr)
        return 1
    if target_commit is not None:
        root = client_root()
        try:
            actual = (
                (root / "client" / "COMMIT").read_text(encoding="utf-8").strip().lower()
                if root
                else "unknown"
            )
        except (OSError, UnicodeError):
            actual = "unknown"
        if service_download and (
            actual != target_commit or _installed_client_version() != version
        ):
            on_failure("installed commit or version differs from requested release")
            print(
                "tokenage: installed commit or version differs from the requested release.",
                file=sys.stderr,
            )
            return 1
        if actual != target_commit:
            print(
                f"  Warning: requested {target_commit[:7]}, installed {actual[:7]}; the server's installer ignored the pin; update the server.",
                file=sys.stderr,
            )
    print("  ✓ client updated")
    print("  ✓ credentials preserved", flush=True)
    return 0


def run_update(
    *,
    check: bool,
    dry_run: bool,
    version: str | None = None,
    list_versions: bool = False,
) -> int:
    if client_root() is None:
        print(
            "tokenage: no client snapshot to update on this machine "
            "(the server updates with tokenage server update)."
        )
        return 0

    installed_commit = _installed_client_commit()
    print(
        f"  Installed client  {_installed_client_version()}  "
        f"(commit {installed_commit[:7] if installed_commit else 'unknown'})"
    )
    return update_client(
        check=check,
        dry_run=dry_run,
        version=version,
        list_versions=list_versions,
    )
