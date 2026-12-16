import asyncio
import base64
import hashlib
import html
import logging
import re
import secrets
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, ValidationError, model_validator

from src.config.app import CONFIG
from src.config.server_config import resolve_server_urls
from src.utils import client_commit, client_version

from ..database import AuthToken, User
from . import google as auth_google
from .signin import check_cli_approve_rate_limit, check_signin_rate_limit
from .tokens import (
    LOCAL_OWNER_EMAIL,
    MintRefused,
    auth_provider,
    get_local_owner,
    get_or_create_user,
    get_user_by_id,
    google_email_allowed,
    list_user_devices,
    list_user_tokens,
    mint_device_tokens,
    mint_token,
    resolve_token,
    revoke_device,
    revoke_token,
    update_user_name,
    update_user_picture,
)

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "tokenage_session"
OAUTH_STATE_COOKIE_NAME = "tokenage_oauth_state"
_NO_STORE = {"Cache-Control": "no-store"}
# The CLI login pages must never be framed: a framed Approve or Copy click
# would let another site drive the login (clickjacking).
_CLI_PAGE_HEADERS = {
    **_NO_STORE,
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
}

router = APIRouter()


def _require_local_owner() -> None:
    """Admin-only routes: the local provider's owner is the only user, so any
    authenticated caller is the admin; denied outright under google."""
    if auth_provider() != "local":
        raise HTTPException(status_code=404)


def _require_google() -> None:
    if auth_provider() != "google":
        raise HTTPException(status_code=404, detail="not found")


_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_FORWARDING_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")


def _hostname(netloc: str) -> str | None:
    try:
        hostname = urlparse(f"//{netloc}").hostname
        return hostname.removesuffix(".") if hostname else None
    except ValueError:
        return None


def is_direct_loopback(request: Request) -> bool:
    """True only for a request that provably never left this machine.

    Peer is loopback, no forwarding headers (a local reverse proxy adds them),
    and the Host header names loopback (DNS-rebinding guard: a rebound public
    name resolves to 127.0.0.1 but keeps its own Host). A state-changing
    request that carries a non-loopback Origin is a cross-site browser request
    and is refused too, so a website can't drive the local owner's API.
    """
    if request.client is None or request.client.host not in _LOOPBACK_PEERS:
        return False
    if any(header in request.headers for header in _FORWARDING_HEADERS):
        return False
    if _hostname(request.headers.get("host", "")) not in _LOOPBACK_HOSTNAMES:
        return False
    origin = request.headers.get("origin")
    if origin is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
        if _hostname(origin.partition("://")[2]) not in _LOOPBACK_HOSTNAMES:
            return False
    return True


def local_owner_allowed(request: Request) -> bool:
    """Tokenless access: local provider and a direct loopback request."""
    return auth_provider() == "local" and is_direct_loopback(request)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def _origin(url: str) -> tuple[str, str, int] | None:
    """Normalize an HTTP origin, including its effective port."""
    try:
        parsed = urlparse(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        return (
            parsed.scheme,
            parsed.hostname.lower(),
            parsed.port
            if parsed.port is not None
            else (443 if parsed.scheme == "https" else 80),
        )
    except ValueError:
        return None


def _require_cookie_origin(request: Request) -> None:
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    source = request.headers.get("origin")
    if source is None:
        source = request.headers.get("referer", "")
    actual = _origin(source)
    if actual is not None:
        # The configured public URL, or the Host the browser addressed. A
        # cross-site page can't set Host. The Host branch also compares the
        # scheme: TLS often terminates before this app sees the request, so an
        # https deployment only accepts an https origin (loopback is a secure
        # context, so browsers keep the Secure cookie there).
        if CONFIG.get("server", {}).get("base_url") and actual == _origin(
            resolve_server_urls(CONFIG)["api_url"]
        ):
            return
        if actual == _origin(f"{actual[0]}://{request.headers.get('host', '')}") and (
            actual[0] == "https"
            or actual[1] in _LOOPBACK_HOSTNAMES
            or not _cookie_is_secure()
        ):
            return
    raise HTTPException(status_code=403, detail="same-origin request required")


def _resolve_request_user(
    request: Request,
    *,
    web_cookie_only: bool = False,
) -> tuple[User, AuthToken | None] | None:
    """Resolve the request to (user, auth_token), or None.

    A valid bearer/cookie token wins. A bearer token that doesn't resolve is
    None (no owner fallback). Otherwise a direct loopback request under the
    local provider is the owner (auth_token None); a stale cookie falls back
    here so it can't lock the owner's browser out. With web_cookie_only,
    bearers and valid non-web cookies are refused even on loopback.
    """
    bearer = _bearer_token(request)
    if web_cookie_only and bearer:
        return None
    token = bearer or request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        resolved = resolve_token(token)
        if web_cookie_only and resolved is not None and resolved[1].kind != "web":
            return None
        if resolved is not None and resolved[1].kind != "ingest":
            if bearer is None:
                _require_cookie_origin(request)
            user, auth_token = resolved
            request.state.user = user
            request.state.auth_token = auth_token
            return user, auth_token
        if bearer:
            return None
    if local_owner_allowed(request):
        user = get_local_owner()
        request.state.user = user
        request.state.auth_token = None
        return user, None
    return None


def get_current_user(request: Request) -> User:
    """Resolve the request to a user; never None.

    Raises 401 for anything unresolved (one message for all cases — callers
    must not learn which). DB outages return a retryable 503: fail closed.
    """
    user = getattr(request.state, "user", None)
    if user is not None:
        return user
    resolved = _resolve_request_user(request)
    if resolved is None:
        raise HTTPException(status_code=401, detail="invalid token")
    return resolved[0]


def _cookie_is_secure() -> bool:
    """`Secure` on the session cookie iff the public API URL is HTTPS.

    Derived from server.base_url (the same source of truth as the OAuth
    redirect URI) — not from the incoming request's scheme, which is wrong
    behind a TLS-terminating reverse proxy.
    """
    return resolve_server_urls(CONFIG)["api_url"].startswith("https://")


def _google_redirect_uri() -> str:
    return resolve_server_urls(CONFIG)["api_url"] + "/auth/google/callback"


def _frontend_redirect(
    origin: str | None = None, auth_error: str | None = None
) -> RedirectResponse:
    """Redirect back to the frontend, preserving its origin when known.

    The origin is captured from the login request, so in Vite dev the browser
    lands back on the dev server; production (frontend served by this app)
    gets an identical same-origin redirect.
    """
    base = f"{origin}/" if origin else "/"
    location = f"{base}?auth_error={auth_error}" if auth_error else base
    response = RedirectResponse(location, status_code=302)
    # Single-use: every callback exit (success or failure) clears the state
    # cookie set by auth_google_login.
    response.delete_cookie(OAUTH_STATE_COOKIE_NAME)
    return response


_DEV_FRONTEND_HOSTS = ("localhost", "127.0.0.1")
_DEV_FRONTEND_PORT = 5173


def _request_frontend_origin(request: Request) -> str | None:
    """The Vite dev server's origin, when the login request came from it.

    Production serves the frontend from this same app (mounted at "/"), so a
    relative "/" redirect is already correct there. The only case worth
    trusting here is the well-known Vite dev port — never an arbitrary
    client-supplied origin, which would make this an open redirect.
    """
    raw = request.headers.get("origin") or request.headers.get("referer")
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _DEV_FRONTEND_HOSTS
        or parsed.port != _DEV_FRONTEND_PORT
    ):
        return None
    return f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"


@router.get("/auth/me")
def auth_me(request: Request):
    """Provider plus the caller's user; user is null (200) when unresolved so
    the frontend can tell "sign in" from "ask the operator for a login link"."""
    resolved = _resolve_request_user(request)
    if resolved is None:
        return {"provider": auth_provider(), "user": None}
    user, auth_token = resolved
    return {
        "provider": auth_provider(),
        "user": {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "picture": user.picture if auth_provider() == "google" else None,
            "created_at": user.created_at,
        },
        "token": (
            {"kind": auth_token.kind, "device_name": auth_token.device_name}
            if auth_token
            else None
        ),
    }


def _browser_label(request: Request) -> str:
    """Extract only coarse browser and OS names; never persist the user agent."""
    ua = request.headers.get("user-agent", "").lower()
    browser = next(
        (
            name
            for marker, name in (
                ("edg/", "Edge"),
                ("opr/", "Opera"),
                ("firefox/", "Firefox"),
                ("crios/", "Chrome"),
                ("chrome/", "Chrome"),
                ("safari/", "Safari"),
            )
            if marker in ua
        ),
        "Browser",
    )
    os_name = next(
        (
            name
            for marker, name in (
                ("windows", "Windows"),
                ("android", "Android"),
                ("iphone", "iOS"),
                ("ipad", "iOS"),
                ("mac os", "macOS"),
                ("linux", "Linux"),
            )
            if marker in ua
        ),
        "Unknown OS",
    )
    return (
        f"{browser} on {os_name}"
        if browser != "Browser" and os_name != "Unknown OS"
        else "browser"
    )


@router.get("/auth/local/login")
def auth_local_login(request: Request, code: str = ""):
    """Redeem a one-time link from `tokenage server login-link` for a session."""
    if auth_provider() != "local":
        raise HTTPException(status_code=404, detail="not found")
    check_signin_rate_limit(request)
    entry = auth_google.pop_login_code(code)
    if entry is None:
        raise HTTPException(status_code=400, detail="invalid or expired link")
    try:
        # A revoke bumps the owner's epoch: a link issued before it is dead.
        plaintext_token, _ = mint_token(
            LOCAL_OWNER_EMAIL,
            kind="web",
            device_name=_browser_label(request),
            token_epoch=int(entry.get("token_epoch") or 0),
        )
    except MintRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    response = _frontend_redirect(_request_frontend_origin(request))
    response.set_cookie(
        SESSION_COOKIE_NAME,
        plaintext_token,
        httponly=True,
        samesite="lax",
        secure=_cookie_is_secure(),
    )
    return response


@router.get("/auth/google/login")
async def auth_google_login(request: Request):
    """Start the Google authorization-code flow (public when auth enabled)."""
    _require_google()
    # Shared-store call: keep it off the event loop (as the auth gate does).
    await asyncio.to_thread(check_signin_rate_limit, request)
    if auth_google.google_credentials() is None:
        raise HTTPException(status_code=503, detail="google oauth not configured")
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    redirect_uri = _google_redirect_uri()
    origin = _request_frontend_origin(request)
    try:
        # Always show Google's account chooser so signing out and back in
        # can pick a different account.
        url = await auth_google.build_authorize_url(
            redirect_uri, state, nonce, prompt="select_account"
        )
    except auth_google.OAuthFlowError:
        logger.exception("Failed to build Google authorize URL")
        raise HTTPException(status_code=503, detail="google oauth not configured")
    response = RedirectResponse(url, status_code=302)
    # Ties the callback to this browser (see auth_google_callback) so a
    # state/code pair captured by one browser can't be completed by another.
    response.set_cookie(
        OAUTH_STATE_COOKIE_NAME,
        auth_google.seal_oauth_state(
            state, {"nonce": nonce, "redirect_uri": redirect_uri, "origin": origin}
        ),
        httponly=True,
        samesite="lax",
        secure=_cookie_is_secure(),
        max_age=auth_google.STATE_TTL_SECONDS,
    )
    return response


def _mint_google_web_session(
    email: str, device_name: str, name: str | None, picture: str | None
) -> str:
    """Capture the user's epoch and mint/update the session off the event loop."""
    user = get_or_create_user(email)
    plaintext_token, user = mint_token(
        email,
        kind="web",
        device_name=device_name,
        token_epoch=user.token_epoch,
    )
    update_user_name(user.id, name)
    update_user_picture(user.id, picture)
    return plaintext_token


@router.get("/auth/google/callback")
async def auth_google_callback(request: Request):
    """Complete the Google flow: verify state, exchange the code, set the cookie."""
    _require_google()
    state = request.query_params.get("state", "")
    # The state cookie ties this callback to the browser that started the
    # login. Without it, an attacker who completes their own Google login and
    # forwards the resulting callback URL to a victim could log the victim's
    # browser into the attacker's account (OAuth login CSRF).
    data = auth_google.open_oauth_state(
        request.cookies.get(OAUTH_STATE_COOKIE_NAME), state
    )
    if data is None:
        if state.startswith("cli."):
            return _cli_error_page(
                "This login link expired or was replaced by a newer login.",
                clear_state=False,
            )
        return _frontend_redirect(auth_error="invalid_state")
    origin = data.get("origin")
    is_cli = isinstance(data.get("cli"), dict)

    def fail(auth_error: str, reason: str) -> Response:
        # A CLI login in a browser that already holds a web session would
        # land on the dashboard, where the SPA drops ?auth_error= silently.
        if is_cli:
            return _cli_error_page(reason)
        return _frontend_redirect(origin, auth_error=auth_error)

    if request.query_params.get("error") or not request.query_params.get("code"):
        reason = (
            "Google sign-in was cancelled or denied."
            if request.query_params.get("error") == "access_denied"
            else "Google sign-in failed."
        )
        return fail("oauth_failed", reason)
    code = request.query_params["code"]
    try:
        token = await auth_google.exchange_code(data["redirect_uri"], code)
        claims = await auth_google.verify_id_token(token, data["nonce"])
    except auth_google.OAuthFlowError:
        logger.exception("Google OAuth callback failed")
        return fail("oauth_failed", "Google sign-in failed.")
    if claims.get("email_verified") is not True:
        return fail(
            "email_unverified", "Google did not return a verified email address."
        )
    email = str(claims.get("email", "")).strip().lower()
    if not email:
        return fail(
            "email_unverified", "Google did not return a verified email address."
        )
    if not google_email_allowed(email):
        # No user/token row is created for a rejected email.
        return fail(
            "not_allowlisted", "That Google account is not allowed to use this server."
        )
    picture = claims.get("picture")
    if not isinstance(picture, str) or len(picture) > 2048:
        picture = None
    else:
        try:
            parsed_picture = urlparse(picture)
            if (
                parsed_picture.scheme != "https"
                or not parsed_picture.hostname
                or any(c.isspace() or ord(c) < 32 for c in picture)
            ):
                picture = None
        except ValueError:
            picture = None
    cli_flow = data.get("cli")
    if isinstance(cli_flow, dict):
        # CLI paste-back flow: no web session is minted — the code page
        # renders the one-time code and the CLI redeems it at exchange.
        user = get_or_create_user(email)
        # Same per-user budget as POST /auth/cli/start: one account must not
        # fill the pending-code namespace through the Google flow.
        try:
            await asyncio.to_thread(check_cli_approve_rate_limit, user.id)
        except HTTPException as exc:
            if exc.status_code != 429:
                raise
            page = _cli_error_page(
                "Too many login attempts. Wait a minute first.",
                status_code=429,
            )
            if exc.headers and "Retry-After" in exc.headers:
                page.headers["Retry-After"] = exc.headers["Retry-After"]
            return page
        update_user_name(user.id, str(claims.get("name") or "").strip() or None)
        update_user_picture(user.id, picture)
        device = _sanitize_device_name(str(cli_flow.get("device_name") or ""))
        code = await asyncio.to_thread(
            _mint_cli_code, user, device, str(cli_flow.get("code_challenge") or "")
        )
        code_response = HTMLResponse(
            _code_page(code, device, email), headers=_CLI_PAGE_HEADERS
        )
        # Not a _frontend_redirect, so clear the state cookie here: this
        # browser cannot replay the callback.
        code_response.delete_cookie(OAUTH_STATE_COOKIE_NAME)
        return code_response
    try:
        plaintext_token = await asyncio.to_thread(
            _mint_google_web_session,
            email,
            _browser_label(request),
            str(claims.get("name") or "").strip() or None,
            picture,
        )
    except MintRefused:
        return _frontend_redirect(origin, auth_error="oauth_failed")
    response = _frontend_redirect(origin)
    response.set_cookie(
        SESSION_COOKIE_NAME,
        plaintext_token,
        httponly=True,
        samesite="lax",
        secure=_cookie_is_secure(),
    )
    return response


@router.post("/auth/logout")
def auth_logout(request: Request, user: User = Depends(get_current_user)):
    """Revoke the authenticating token and clear the session cookie."""
    auth_token = getattr(request.state, "auth_token", None)
    if auth_token is not None:
        revoke_token(auth_token.id, user.id)
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response


@router.get("/auth/devices")
def auth_devices(
    request: Request,
    include_revoked: bool = False,
    user: User = Depends(get_current_user),
):
    """List installed machines, legacy tokens, and individual web sessions."""
    auth_token = getattr(request.state, "auth_token", None)
    current_id = auth_token.id if auth_token is not None else None
    current_device_id = auth_token.device_id if auth_token is not None else None
    tokens = list_user_tokens(user.id)
    return {
        "web_sessions": [
            {
                "id": token.id,
                "device_name": token.device_name or "browser",
                "created_at": token.created_at,
                "last_used_at": token.last_used_at,
                "current": token.id == current_id,
            }
            for token in tokens
            if token.kind == "web"
        ],
        "devices": [
            {
                "id": device.id,
                "kind": "client",
                "device_name": device.device_name,
                "created_at": device.created_at,
                "last_used_at": device.last_seen_at,
                "client_version": device.client_version,
                "client_commit": device.client_commit,
                "current": device.id == current_device_id,
                "revoked_at": device.revoked_at,
            }
            for device in list_user_devices(user.id, include_revoked=include_revoked)
        ]
        + [
            {
                "id": device.id,
                "kind": device.kind,
                "device_name": device.device_name,
                "created_at": device.created_at,
                "last_used_at": device.last_used_at,
                "client_version": None,
                "client_commit": None,
                "current": device.id == current_id,
            }
            for device in tokens
            if device.device_id is None and device.kind == "cli"
        ],
    }


@router.post("/auth/devices/{device_id}/revoke")
def auth_devices_revoke(
    device_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    """Revoke a machine or legacy token owned by the caller."""
    token = request.state.auth_token
    if token is not None and token.kind != "web":
        # Legacy CLI tokens appear as their own device in GET /auth/devices.
        if device_id != (token.device_id or token.id):
            raise HTTPException(status_code=404, detail="not found")
    if not revoke_device(device_id, user.id) and not revoke_token(device_id, user.id):
        raise HTTPException(status_code=404, detail="not found")
    return Response(status_code=204)


# ------------------------------------------------------- CLI login (PR 3)
#
# Paste-back flow: the browser renders a short human-typeable one-time code
# and the user pastes it into the terminal — one flow for local, SSH, and
# cross-device (phone-browser) logins. The code is PKCE S256-bound to the
# CLI's code_challenge and redeemed at /auth/cli/exchange with the
# verifier. Non-Google providers require a web session cookie or the direct
# loopback owner to approve on the confirm page. Google always uses
# prompt=select_account so a different account can be picked,
# and the CLI callback mints no web session (the existing one is untouched).

_CODE_CHALLENGE_RE = re.compile(r"[A-Za-z0-9\-_]{43,128}")
_DEFAULT_DEVICE_NAME = "cli-device"
# RFC 8628 §6.1 unambiguous alphabet; 3 groups of 4 (~52 bits).
_CLI_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"


class CliExchangeRequest(BaseModel):
    # Capped: this is a public (auth-gated) endpoint taking unbounded strings.
    # installation_key stays optional here so pydantic's 422 never echoes the
    # secret in its error body; the handler checks it and returns a static 422.
    code: str | None = Field(default=None, max_length=256)
    code_verifier: str | None = Field(default=None, max_length=256)
    installation_key: str | None = Field(default=None, max_length=128)
    ingest_token: str | None = Field(
        default=None, max_length=256, pattern=r"^[\x20-\x7E]*$", repr=False
    )
    client_version: str | None = Field(default=None, max_length=64)
    client_commit: str | None = Field(default=None, max_length=40)

    @model_validator(mode="wrap")
    @classmethod
    def _validate_without_echoing_secrets(cls, data, handler):
        try:
            return handler(data)
        except ValidationError:
            # Pydantic includes rejected input in type/length errors, including
            # secrets on malformed requests. Match the handler's static 422s.
            raise HTTPException(
                status_code=422, detail="invalid exchange request"
            ) from None


def _sanitize_device_name(raw: str | None) -> str:
    cleaned = "".join(c for c in (raw or "").strip() if c.isprintable())
    return cleaned[:64] or _DEFAULT_DEVICE_NAME


def _normalize_cli_code(raw: str) -> str:
    """Uppercase, strip whitespace and hyphens (what a human may retype)."""
    return "".join(raw.split()).upper().replace("-", "")


def _validate_cli_start_params(
    code_challenge: str | None, device_name: str | None
) -> tuple[str, str]:
    if not code_challenge or not _CODE_CHALLENGE_RE.fullmatch(code_challenge):
        raise HTTPException(status_code=422, detail="invalid code_challenge")
    return code_challenge, _sanitize_device_name(device_name)


def _mint_cli_code(
    user: User,
    device_name: str,
    code_challenge: str,
    approver: AuthToken | None = None,
) -> str:
    code = "-".join(
        "".join(secrets.choice(_CLI_CODE_ALPHABET) for _ in range(4)) for _ in range(3)
    )
    # Storage key is the normalized form (what the exchange looks up).
    auth_google.store_cli_code(
        _normalize_cli_code(code),
        {
            "user_id": user.id,
            "device_name": device_name,
            "code_challenge": code_challenge,
            # Revoking the approving session, the device or the user kills the
            # unredeemed code (checked in mint_device_tokens).
            "approver_token_id": approver.id if approver is not None else None,
            "token_epoch": user.token_epoch,
        },
    )
    return code


# The CLI login pages are server-rendered, so they cannot use the dashboard's
# bundle. These tokens mirror frontend/src/index.css (:root and the dark
# palette), and the logo is the mark from frontend/public/favicon.svg inlined,
# so the pages stay self-contained even when the dashboard was never built.
# They follow the OS setting through prefers-color-scheme: the dashboard's
# explicit theme toggle cannot reach a page the dashboard does not serve.
_CLI_PAGE_CSS = """
:root {
  color-scheme: light;
  --main-bg: #fafafa;
  --card-bg: #ffffff;
  --border-color: #e5e5e5;
  --border-strong: #d4d4d4;
  --surface-sunken: #f5f5f5;
  --text-primary: #171717;
  --text-secondary: #525252;
  --text-muted: #8a8a8a;
  --badge-error-bg: #fdf2f2;
  --badge-error-text: #a23b3b;
  --badge-warn-bg: #fbf5e9;
  --badge-warn-text: #8a6620;
  --btn-primary-bg: #171717;
  --btn-primary-fg: #ffffff;
  --color-green: oklch(0.55 0.150 152);
  --r-sm: 4px;
  --r-md: 6px;
  --font-sans: 'Inter', ui-sans-serif, system-ui, -apple-system, 'PingFang SC',
    'Microsoft YaHei', sans-serif;
  --font-mono: 'SF Mono', 'Cascadia Code', 'Fira Code', monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --main-bg: #111111;
    --card-bg: #161616;
    --border-color: #262626;
    --border-strong: #333333;
    --surface-sunken: #1c1c1c;
    --text-primary: #ededed;
    --text-secondary: #a3a3a3;
    --text-muted: #737373;
    --badge-error-bg: rgba(239, 128, 128, 0.12);
    --badge-error-text: #e59a9a;
    --badge-warn-bg: rgba(200, 168, 108, 0.12);
    --badge-warn-text: #c8a86c;
    --btn-primary-bg: #ededed;
    --btn-primary-fg: #111111;
    --color-green: oklch(0.78 0.165 152);
  }
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--main-bg);
  color: var(--text-primary);
  font-family: var(--font-sans);
  font-size: 13px;
  line-height: 1.45;
  -webkit-font-smoothing: antialiased;
}
.card {
  width: 100%;
  max-width: 400px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 32px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: var(--r-md);
  text-align: center;
  overflow-wrap: anywhere;
}
.logo { display: block; width: 32px; height: 32px; margin: 0 auto; }
h2 { font-size: 16px; font-weight: 600; color: var(--text-primary); }
p { color: var(--text-secondary); line-height: 1.5; }
b { color: var(--text-primary); font-weight: 600; }
p code {
  padding: 1px 4px;
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-primary);
  background: var(--surface-sunken);
  border-radius: var(--r-sm);
}
#cli-code {
  display: inline-block;
  padding: 10px 14px;
  font-family: var(--font-mono);
  font-size: 1.75rem;
  letter-spacing: 0.12em;
  color: var(--text-primary);
  background: var(--surface-sunken);
  border: 1px solid var(--border-color);
  border-radius: var(--r-md);
}
button {
  font: inherit;
  cursor: pointer;
  border: none;
  background: none;
  color: inherit;
}
.btn-primary {
  padding: 6px 14px;
  background: var(--btn-primary-bg);
  color: var(--btn-primary-fg);
  border: 1px solid var(--btn-primary-bg);
  border-radius: var(--r-md);
  font-size: 12px;
  font-weight: 500;
}
.btn-primary:hover { opacity: 0.88; }
:focus-visible { outline: 2px solid var(--color-green); outline-offset: 2px; }
#copy-status { color: var(--text-secondary); font-size: 12px; }
.warn {
  padding: 10px 14px;
  background: var(--badge-warn-bg);
  color: var(--badge-warn-text);
  border-radius: var(--r-md);
  font-size: 12px;
  text-align: left;
}
.error {
  padding: 10px 14px;
  background: var(--badge-error-bg);
  color: var(--badge-error-text);
  border-radius: var(--r-md);
  font-size: 13px;
  font-weight: 500;
  text-align: left;
}
.warn b { color: inherit; }
.actions {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  margin-top: 6px;
}
.actions a { color: var(--text-muted); font-size: 12px; text-decoration: none; }
.actions a:hover { color: var(--text-primary); }
"""

_CLI_PAGE_LOGO = """<svg class="logo" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" aria-hidden="true" focusable="false">
<defs><linearGradient id="g" x1="10" x2="54" y1="8" y2="56" gradientUnits="userSpaceOnUse">
<stop stop-color="#1456f0"/><stop offset=".55" stop-color="#3daeff"/><stop offset="1" stop-color="#ea5ec1"/>
</linearGradient></defs>
<rect width="64" height="64" fill="#181e25" rx="18"/>
<path fill="url(#g)" d="M16 17h32v8H36v22h-8V25H16v-8Z"/>
<circle cx="46" cy="18" r="5" fill="#fff" fill-opacity=".86"/>
</svg>"""


def _cli_page(title: str, body: str) -> str:
    """Wrap a CLI login page body in the shared dashboard-style shell."""
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n"
        f"<style>{_CLI_PAGE_CSS}</style></head>\n"
        f'<body><main class="card">{_CLI_PAGE_LOGO}\n{body}\n</main></body></html>'
    )


def _confirm_page(user: User, device_name: str, code_challenge: str) -> str:
    return _cli_page(
        "tokenage CLI login",
        f"""<h2>CLI login request</h2>
<p>A CLI on device <b>{html.escape(device_name)}</b> is requesting access to
tokenage as <b>{html.escape(user.email)}</b>.</p>
<p class="warn"><b>Only approve logins you started in a terminal you are looking at.</b></p>
<form method="post" action="/auth/cli/start" class="actions">
<input type="hidden" name="code_challenge" value="{html.escape(code_challenge, quote=True)}">
<input type="hidden" name="device_name" value="{html.escape(device_name, quote=True)}">
<button type="submit" class="btn-primary">Approve</button>
<a href="/">Cancel</a>
</form>""",
    )


def _cli_error_page(
    reason: str, *, status_code: int = 400, clear_state: bool = True
) -> HTMLResponse:
    response = HTMLResponse(
        _cli_page(
            "tokenage CLI login",
            f"""<h2>CLI login failed</h2>
<p class="error">{html.escape(reason)}</p>
<p>Run <code>tokenage login</code> again to try again.</p>""",
        ),
        status_code=status_code,
        headers=_CLI_PAGE_HEADERS,
    )
    if clear_state:
        response.delete_cookie(OAUTH_STATE_COOKIE_NAME)
    return response


def _code_page(code: str, device_name: str, email: str) -> str:
    return _cli_page(
        "tokenage CLI login",
        f"""<h2>CLI login code</h2>
<p>Paste this code into your terminal
for <b>{html.escape(email)}</b>
(device <b>{html.escape(device_name)}</b>):</p>
<p><code id="cli-code">{html.escape(code)}</code></p>
<p><button type="button" id="copy-button" class="btn-primary" onclick="copyCode()">Copy</button>
<span id="copy-status" role="status" aria-live="polite"></span></p>
<p class="warn"><b>Only paste this code into a terminal you are looking at.</b> Never give it to anyone else; if you did not start this login, close this page.</p>
<script>
var resetTimer = null;

// The only feedback writer: it always cancels the pending reset first, so an
// older timer can never wipe a newer message.
function setFeedback(label, status, autoClear) {{
  clearTimeout(resetTimer);
  resetTimer = null;
  document.getElementById('copy-button').textContent = label;
  document.getElementById('copy-status').textContent = status;
  if (autoClear) {{
    resetTimer = setTimeout(function () {{
      setFeedback('Copy', '', false);
    }}, 2000);
  }}
}}

// Select the code without announcing anything: the legacy copy needs a
// selection, and so does a manual Ctrl+C / Cmd+C. Returns the selection.
function selectCode() {{
  var selection = window.getSelection();
  if (!selection) {{
    return null;
  }}
  var range = document.createRange();
  range.selectNodeContents(document.getElementById('cli-code'));
  selection.removeAllRanges();
  selection.addRange(range);
  return selection;
}}

// The legacy copy. It reports nothing itself: a success drops the selection,
// a failure leaves the code selected for the manual hint.
function legacyCopy() {{
  var selection = selectCode();
  var copied = false;
  try {{
    copied = document.execCommand('copy');
  }} catch (err) {{
    copied = false;
  }}
  if (copied && selection) {{
    selection.removeAllRanges();
  }}
  return copied;
}}

// The last resort: keep the code selected and ask for a manual copy.
function manualCopy() {{
  selectCode();
  setFeedback('Copy', 'Code selected. Press Ctrl+C / Cmd+C, or copy it manually.', false);
}}

// Announce the outcome of a legacy copy, or of the manual fallback.
function copyWithFallback() {{
  if (legacyCopy()) {{
    setFeedback('Copied', 'Code copied to the clipboard.', true);
  }} else {{
    manualCopy();
  }}
}}

function copyCode() {{
  var text = document.getElementById('cli-code').textContent;
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    // A rejection settles a moment after the click, but browsers keep the
    // click's user activation for a few seconds, so the legacy copy usually
    // still works; only when it fails does the manual hint appear.
    navigator.clipboard.writeText(text).then(function () {{
      setFeedback('Copied', 'Code copied to the clipboard.', true);
    }}, copyWithFallback);
    return;
  }}
  // No Clipboard API (plain HTTP): this click's user gesture authorises the
  // legacy copy directly.
  copyWithFallback();
}}
</script>""",
    )


@router.get("/auth/cli/start")
async def auth_cli_start(
    request: Request,
    code_challenge: str | None = None,
    device_name: str | None = None,
):
    """Show CLI confirmation to web cookie holders and direct loopback owners.

    Google always requires the account chooser, even with a web session.
    """
    challenge, device = _validate_cli_start_params(code_challenge, device_name)
    if auth_provider() != "google":
        resolved = _resolve_request_user(request, web_cookie_only=True)
        if resolved is not None:
            return HTMLResponse(
                _confirm_page(resolved[0], device, challenge), headers=_CLI_PAGE_HEADERS
            )
        raise HTTPException(
            status_code=401,
            detail="login required: run `tokenage server login-link` on the server",
        )
    await asyncio.to_thread(check_signin_rate_limit, request)
    if auth_google.google_credentials() is None:
        raise HTTPException(status_code=503, detail="google oauth not configured")
    state = "cli." + secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    redirect_uri = _google_redirect_uri()
    try:
        url = await auth_google.build_authorize_url(
            redirect_uri, state, nonce, prompt="select_account"
        )
    except auth_google.OAuthFlowError:
        logger.exception("Failed to build Google authorize URL")
        raise HTTPException(status_code=503, detail="google oauth not configured")
    response = RedirectResponse(url, status_code=302)
    response.set_cookie(
        OAUTH_STATE_COOKIE_NAME,
        auth_google.seal_oauth_state(
            state,
            {
                "nonce": nonce,
                "redirect_uri": redirect_uri,
                "origin": None,
                "cli": {"code_challenge": challenge, "device_name": device},
            },
        ),
        httponly=True,
        samesite="lax",
        secure=_cookie_is_secure(),
        max_age=auth_google.STATE_TTL_SECONDS,
    )
    return response


@router.post("/auth/cli/start")
def auth_cli_start_approve(
    request: Request,
    code_challenge: str | None = Form(default=None),
    device_name: str | None = Form(default=None),
):
    """Approve via a web session cookie or the direct loopback owner.

    Bearers are refused even on loopback. Google requires the OAuth flow.

    Cookies require a matching Origin or Referer. The loopback owner rule
    also refuses a cross-site Origin (see is_direct_loopback).
    """
    challenge, device = _validate_cli_start_params(code_challenge, device_name)
    if auth_provider() == "google":
        raise HTTPException(status_code=401, detail="login required")
    resolved = _resolve_request_user(request, web_cookie_only=True)
    if resolved is None:
        raise HTTPException(status_code=401, detail="login required")
    check_cli_approve_rate_limit(resolved[0].id)
    code = _mint_cli_code(resolved[0], device, challenge, resolved[1])
    return HTMLResponse(
        _code_page(code, device, resolved[0].email), headers=_CLI_PAGE_HEADERS
    )


@router.post("/auth/cli/exchange")
def auth_cli_exchange(body: CliExchangeRequest):
    """Redeem a one-time code with its PKCE verifier for device tokens."""
    if not body.code or not body.code_verifier:
        # One message for all failures — no oracle for which half was wrong.
        raise HTTPException(status_code=400, detail="invalid code")
    # Format-check the client fields before the code is consumed: a malformed
    # client_version/client_commit would otherwise burn a one-time code the
    # user then has to re-request. 422 (not 400) so the CLI's "wrong code,
    # paste again" retry loop stops instead of re-sending an identical body.
    if not body.installation_key or not re.fullmatch(
        r"[A-Za-z0-9_-]{43,128}", body.installation_key
    ):
        raise HTTPException(status_code=422, detail="invalid installation_key")
    if body.client_version is not None and client_version(body.client_version) is None:
        raise HTTPException(status_code=422, detail="invalid client_version")
    if body.client_commit is not None:
        body.client_commit = client_commit(body.client_commit)
        if body.client_commit is None:
            raise HTTPException(status_code=422, detail="invalid client_commit")
    entry = auth_google.pop_cli_code(_normalize_cli_code(body.code))
    if entry is None:
        raise HTTPException(status_code=400, detail="invalid code")
    challenge = str(entry.get("code_challenge") or "")
    verifier_digest = hashlib.sha256(body.code_verifier.encode("utf-8")).digest()
    derived = base64.urlsafe_b64encode(verifier_digest).rstrip(b"=").decode("ascii")
    if not secrets.compare_digest(derived, challenge):
        raise HTTPException(status_code=400, detail="invalid code")
    user = get_user_by_id(str(entry.get("user_id") or ""))
    if user is None:
        raise HTTPException(status_code=400, detail="invalid code")
    approver_id = entry.get("approver_token_id")
    device_name = _sanitize_device_name(str(entry.get("device_name") or ""))
    try:
        cli_token, ingest_token, device = mint_device_tokens(
            user.id,
            body.installation_key,
            device_name,
            client_version=body.client_version,
            client_commit=body.client_commit,
            keep_ingest_token=body.ingest_token,
            # Codes minted before the epoch existed count as epoch 0.
            token_epoch=int(entry.get("token_epoch") or 0),
            approver_token_id=str(approver_id) if approver_id else None,
        )
    except MintRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    urls = resolve_server_urls(CONFIG)
    return {
        "user": {"id": user.id, "email": user.email, "name": user.name},
        "device_name": device_name,
        "device_id": device.id,
        "cli_token": cli_token,
        "ingest_token": ingest_token,
        "otlp": {
            "endpoint": urls["otlp_url"],
            "logs_endpoint": f"{urls['otlp_url']}/v1/logs",
        },
    }
