"""Tests for PR 3 CLI login flow (docs/design/specs/pr3-cli-login-flow.md).

The Google handshake is mocked at the same seam functions as
test_auth_web.py; the one-time code + PKCE exchange run for real.
"""

import asyncio
import base64
import hashlib
import json
import re
import secrets
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.conftest import asgi_post, drain

SESSION_COOKIE = "tokenage_session"
OAUTH_STATE_COOKIE = "tokenage_oauth_state"


def _routes_module():
    import src.auth.routes as auth_routes

    return auth_routes


def _enable_auth(
    monkeypatch,
    allowlist=(),
    client_id="test-client-id",
    client_secret="test-client-secret",
):
    import src.config.app

    monkeypatch.setitem(
        src.config.app.CONFIG,
        "auth",
        {
            "provider": "google",
            "allowlist": list(allowlist),
            "google_client_id": client_id,
            "google_client_secret": client_secret,
        },
    )


def _mock_google_flow(api_module, monkeypatch, *, email="a@example.com"):
    async def fake_exchange(redirect_uri, code):
        return {"id_token": "fake-id-token", "access_token": "fake-access"}

    async def fake_verify(token, nonce):
        return {
            "email": email,
            "email_verified": True,
            "name": "Alice",
            "sub": "google-123",
        }

    async def fake_build(redirect_uri, state, nonce, prompt=None):
        url = (
            f"https://accounts.google.com/o/oauth2/v2/auth?"
            f"redirect_uri={redirect_uri}&state={state}&nonce={nonce}"
        )
        return f"{url}&prompt={prompt}" if prompt else url

    monkeypatch.setattr(_routes_module().auth_google, "exchange_code", fake_exchange)
    monkeypatch.setattr(_routes_module().auth_google, "verify_id_token", fake_verify)
    monkeypatch.setattr(_routes_module().auth_google, "build_authorize_url", fake_build)


def _pkce_pair():
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def _start_params(device="myhost"):
    _, challenge = _pkce_pair()
    return {"code_challenge": challenge, "device_name": device}


def _web_login(api_module, monkeypatch, client, email="a@example.com"):
    """Run the mocked web flow and leave the session cookie on `client`."""
    _mock_google_flow(api_module, monkeypatch, email=email)
    client.headers["origin"] = str(client.base_url).rstrip("/")
    response = client.get("/auth/google/login", follow_redirects=False)
    assert response.status_code == 302
    state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
    callback = client.get(
        f"/auth/google/callback?code=the-code&state={state}", follow_redirects=False
    )
    assert callback.status_code == 302
    assert client.cookies.get(SESSION_COOKIE)


def _exchange(client, code, verifier, **extra):
    extra.setdefault("installation_key", secrets.token_urlsafe(32))
    return client.post(
        "/auth/cli/exchange",
        json={"code": code, "code_verifier": verifier, **extra},
    )


def _approve_and_exchange(client, device_name, **extra):
    verifier, challenge = _pkce_pair()
    approved = client.post(
        "/auth/cli/start",
        data={"code_challenge": challenge, "device_name": device_name},
    )
    assert approved.status_code == 200
    return _exchange(client, _code_from_page(approved.text), verifier, **extra)


def _code_from_page(text: str) -> str:
    match = re.search(r'id="cli-code"[^>]*>([^<]+)<', text)
    assert match, "code page did not contain the cli-code element"
    return match.group(1)


def test_code_page_has_copy_button_and_status():
    """Smoke test of the page's structure; the script itself is not executed."""
    page = _routes_module()._code_page("ABCD-EFGH-JKLM", "my-laptop", "you@example.com")

    # The code stays the only text of the cli-code element.
    assert _code_from_page(page) == "ABCD-EFGH-JKLM"
    assert 'id="copy-button"' in page
    assert 'id="copy-status"' in page
    assert 'role="status"' in page
    assert 'aria-live="polite"' in page


def _assert_not_frameable(response):
    """Every CLI login page must refuse to be framed (clickjacking guard)."""
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"


def test_cli_pages_are_not_frameable(api_module, fresh_db):
    """Clickjacking guard: the confirm, code and error pages refuse framing."""
    client = TestClient(api_module.app)
    params = _start_params()
    for page in (
        client.get("/auth/cli/start", params=params),
        client.post("/auth/cli/start", data=params),
    ):
        assert page.status_code == 200
        _assert_not_frameable(page)
    _assert_not_frameable(_routes_module()._cli_error_page("boom"))


@pytest.mark.parametrize("outcome", ["code", "error"])
def test_google_callback_cli_pages_are_not_frameable(
    api_module, monkeypatch, fresh_db, outcome
):
    """The hosted path renders both pages through the Google callback."""
    _enable_auth(monkeypatch)
    _mock_google_flow(api_module, monkeypatch)
    client = TestClient(api_module.app)
    _, challenge = _pkce_pair()
    start = client.get(
        "/auth/cli/start",
        params={"code_challenge": challenge, "device_name": "myhost"},
        follow_redirects=False,
    )
    assert start.status_code == 302
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]

    if outcome == "code":
        callback = client.get(
            f"/auth/google/callback?code=the-code&state={state}", follow_redirects=False
        )
        assert callback.status_code == 200
        assert _code_from_page(callback.text)
    else:
        callback = client.get(
            f"/auth/google/callback?error=access_denied&state={state}",
            follow_redirects=False,
        )
        assert callback.status_code == 400
        assert "CLI login failed" in callback.text
    assert callback.headers["cache-control"] == "no-store"
    _assert_not_frameable(callback)


def _token_rows(fresh_db):
    engine = fresh_db.database_module.get_engine(fresh_db.db_path)
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT kind, device_name, device_id IS NOT NULL, revoked_at"
                " FROM auth_tokens"
            )
        ).all()


# ---------------------------------------------------------------- disabled


def test_cli_start_without_a_user_is_401_under_local_provider(api_module):
    remote = TestClient(
        api_module.app, client=("203.0.113.9", 5), base_url="http://tracker.example"
    )
    response = remote.get("/auth/cli/start", params=_start_params())
    assert response.status_code == 401
    assert "login-link" in response.json()["detail"]
    assert remote.post("/auth/cli/start", data=_start_params()).status_code == 401


# ------------------------------------------------- Google ignores web session


def test_google_cli_start_ignores_web_session_and_exchanges_for_google_account(
    api_module, monkeypatch, fresh_db
):
    # Under the google provider a held web session no longer shortcuts to the
    # confirm page: GET always redirects to Google with the account chooser,
    # and the CLI callback must not replace the existing web session cookie.
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client, email="a@example.com")
    web_session = client.cookies.get(SESSION_COOKIE)
    assert web_session
    # Google now returns a different account than the session's.
    _mock_google_flow(api_module, monkeypatch, email="b@example.com")
    verifier, challenge = _pkce_pair()
    params = {
        "code_challenge": challenge,
        "device_name": "<evil>host",
    }

    start = client.get("/auth/cli/start", params=params, follow_redirects=False)
    assert start.status_code == 302
    query = parse_qs(urlparse(start.headers["location"]).query)
    assert query["prompt"] == ["select_account"]
    state = query["state"][0]

    callback = client.get(
        f"/auth/google/callback?code=the-code&state={state}", follow_redirects=False
    )
    assert callback.status_code == 200
    assert "location" not in callback.headers
    assert callback.headers["cache-control"] == "no-store"
    # CLI callback sets no web session; the a@example.com one still works.
    assert callback.cookies.get(SESSION_COOKIE) is None
    assert client.cookies.get(SESSION_COOKIE) == web_session
    assert client.get("/auth/me").json()["user"]["email"] == "a@example.com"
    # Attacker-influenced device name is escaped in the reflected code page.
    assert "&lt;evil&gt;host" in callback.text
    # The code page names the account the code is for.
    assert "b@example.com" in callback.text
    code = _code_from_page(callback.text)
    assert re.fullmatch(
        r"[BCDFGHJKLMNPQRSTVWXZ]{4}(-[BCDFGHJKLMNPQRSTVWXZ]{4}){2}", code
    )

    exchanged = _exchange(client, code, verifier)
    assert exchanged.status_code == 200
    body = exchanged.json()
    assert body["user"]["email"] == "b@example.com"
    assert body["device_name"] == "<evil>host"
    assert body["device_id"]
    assert body["cli_token"].startswith("tokenage_cli_")
    assert body["ingest_token"].startswith("tokenage_ingest_")
    assert body["otlp"]["endpoint"].endswith("/otlp")
    assert body["otlp"]["logs_endpoint"] == body["otlp"]["endpoint"] + "/v1/logs"

    kinds = sorted(
        (kind, device, linked, revoked is None)
        for kind, device, linked, revoked in _token_rows(fresh_db)
    )
    # 1 web (from _web_login, unlinked) + 1 linked cli + 1 linked ingest.
    assert kinds == [
        ("cli", "<evil>host", True, True),
        ("ingest", "<evil>host", True, True),
        ("web", "browser", False, True),
    ]


@pytest.mark.parametrize(
    "mode",
    [
        "not_allowlisted",
        "access_denied",
        "exchange_error",
        "verify_error",
        "unverified",
    ],
)
def test_google_cli_callback_error_renders_page_for_signed_in_browser(
    api_module, monkeypatch, fresh_db, mode
):
    # A signed-in browser that goes through Google for a CLI login must see
    # the failure on an HTML page: a /?auth_error= redirect would land on the
    # existing account's dashboard, where the SPA drops the error silently.
    _enable_auth(monkeypatch, allowlist=["a@example.com"])
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client, email="a@example.com")
    web_session = client.cookies.get(SESSION_COOKIE)
    assert web_session
    _mock_google_flow(api_module, monkeypatch, email="b@example.com")
    auth_google = _routes_module().auth_google
    if mode == "exchange_error":

        async def failing_exchange(redirect_uri, code):
            raise auth_google.OAuthFlowError("boom")

        monkeypatch.setattr(auth_google, "exchange_code", failing_exchange)
    elif mode == "verify_error":

        async def failing_verify(token, nonce):
            raise auth_google.OAuthFlowError("boom")

        monkeypatch.setattr(auth_google, "verify_id_token", failing_verify)
    elif mode == "unverified":

        async def unverified_verify(token, nonce):
            return {
                "email": "b@example.com",
                "email_verified": False,
                "name": "Bob",
                "sub": "google-123",
            }

        monkeypatch.setattr(auth_google, "verify_id_token", unverified_verify)
    verifier, challenge = _pkce_pair()
    start = client.get(
        "/auth/cli/start",
        params={"code_challenge": challenge, "device_name": "myhost"},
        follow_redirects=False,
    )
    assert start.status_code == 302
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    assert client.cookies.get(OAUTH_STATE_COOKIE)

    if mode == "access_denied":
        callback = client.get(
            f"/auth/google/callback?error=access_denied&state={state}",
            follow_redirects=False,
        )
        assert "cancelled or denied" in callback.text
    else:
        callback = client.get(
            f"/auth/google/callback?code=the-code&state={state}",
            follow_redirects=False,
        )
        expected = {
            "not_allowlisted": "not allowed to use this server",
            "exchange_error": "Google sign-in failed.",
            "verify_error": "Google sign-in failed.",
            "unverified": "Google did not return a verified email address.",
        }[mode]
        assert expected in callback.text

    assert callback.status_code == 400
    assert "location" not in callback.headers
    assert "text/html" in callback.headers["content-type"]
    assert callback.headers["cache-control"] == "no-store"
    assert "CLI login failed" in callback.text
    assert "tokenage login" in callback.text
    # The single-use OAuth state cookie is cleared; the web session is not.
    assert OAUTH_STATE_COOKIE in callback.headers["set-cookie"]
    assert client.cookies.get(OAUTH_STATE_COOKIE) is None
    assert callback.cookies.get(SESSION_COOKIE) is None
    assert client.cookies.get(SESSION_COOKIE) == web_session
    assert client.get("/auth/me").json()["user"]["email"] == "a@example.com"


def test_google_cli_callback_invalid_state_renders_error_page(
    api_module, monkeypatch, fresh_db
):
    # A CLI callback whose state no longer matches the cookie (expired, or a
    # newer login overwrote it) must show the CLI error page in a signed-in
    # browser instead of silently redirecting to the dashboard — and must not
    # delete the state cookie, which may belong to the newer login.
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client, email="a@example.com")
    web_session = client.cookies.get(SESSION_COOKIE)
    assert web_session

    # A plain (web) invalid state still redirects.
    plain = client.get(
        "/auth/google/callback?code=the-code&state=badplain", follow_redirects=False
    )
    assert plain.status_code == 302
    assert plain.headers["location"] == "/?auth_error=invalid_state"

    _mock_google_flow(api_module, monkeypatch, email="b<evil>@example.com")
    states = []
    for _ in range(2):
        _, challenge = _pkce_pair()
        start = client.get(
            "/auth/cli/start",
            params={"code_challenge": challenge, "device_name": "myhost"},
            follow_redirects=False,
        )
        assert start.status_code == 302
        states.append(parse_qs(urlparse(start.headers["location"]).query)["state"][0])
    assert all(state.startswith("cli.") for state in states)
    cookie_before = client.cookies.get(OAUTH_STATE_COOKIE)
    assert cookie_before

    stale = client.get(
        f"/auth/google/callback?code=the-code&state={states[0]}",
        follow_redirects=False,
    )
    assert stale.status_code == 400
    assert "location" not in stale.headers
    assert "text/html" in stale.headers["content-type"]
    assert "expired" in stale.text
    assert "replaced by a newer login" in stale.text
    assert "tokenage login" in stale.text
    assert OAUTH_STATE_COOKIE not in stale.headers.get("set-cookie", "")
    assert client.cookies.get(OAUTH_STATE_COOKIE) == cookie_before
    assert client.cookies.get(SESSION_COOKIE) == web_session
    assert client.get("/auth/me").json()["user"]["email"] == "a@example.com"

    # The newer login still completes, and its code page names the chosen
    # account (escaped).
    callback = client.get(
        f"/auth/google/callback?code=the-code&state={states[1]}",
        follow_redirects=False,
    )
    assert callback.status_code == 200
    assert _code_from_page(callback.text)
    assert "b&lt;evil&gt;@example.com" in callback.text
    assert "b<evil>@example.com" not in callback.text


def test_real_build_authorize_url_forwards_prompt_offline(api_module, monkeypatch):
    # The real authlib builder (not the fake above): Google's authorize URL
    # is pinned in src/auth/google.py and building the URL is local string
    # formatting, so this needs no network stub.
    _enable_auth(monkeypatch)
    auth_google = _routes_module().auth_google

    async def build():
        with_prompt = await auth_google.build_authorize_url(
            "http://test/auth/google/callback",
            "state1",
            "nonce1",
            prompt="select_account",
        )
        without_prompt = await auth_google.build_authorize_url(
            "http://test/auth/google/callback", "state2", "nonce2"
        )
        return with_prompt, without_prompt

    with_prompt, without_prompt = asyncio.run(build())
    assert urlparse(with_prompt).netloc == "accounts.google.com"
    with_query = parse_qs(urlparse(with_prompt).query)
    assert with_query["prompt"] == ["select_account"]
    assert with_query["state"] == ["state1"]
    assert with_query["nonce"] == ["nonce1"]
    without_query = parse_qs(urlparse(without_prompt).query)
    assert "prompt" not in without_query
    assert without_query["state"] == ["state2"]


def test_post_without_session_is_401(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    response = client.post("/auth/cli/start", data=_start_params())
    assert response.status_code == 401


def test_cli_bearer_cannot_approve_another_login(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    browser = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, browser)
    exchanged = _approve_and_exchange(browser, "first-device")
    assert exchanged.status_code == 200
    token = exchanged.json()["cli_token"]

    client = TestClient(api_module.app)
    google = _routes_module().auth_google
    with patch.object(google, "store_cli_code", wraps=google.store_cli_code) as store:
        response = client.post(
            "/auth/cli/start",
            data=_start_params("second-device"),
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 401
    assert response.json()["detail"] == "login required"
    store.assert_not_called()


# ------------------------------------------------------------ Google path


def test_google_path_renders_code_page_without_web_session(
    api_module, monkeypatch, fresh_db
):
    _enable_auth(monkeypatch)
    _mock_google_flow(api_module, monkeypatch)
    client = TestClient(api_module.app)
    verifier, challenge = _pkce_pair()
    params = {
        "code_challenge": challenge,
        "device_name": "myhost",
    }

    start = client.get("/auth/cli/start", params=params, follow_redirects=False)
    assert start.status_code == 302
    assert start.headers["location"].startswith("https://accounts.google.com/")
    query = parse_qs(urlparse(start.headers["location"]).query)
    assert query["prompt"] == ["select_account"]
    state = query["state"][0]

    callback = client.get(
        f"/auth/google/callback?code=the-code&state={state}", follow_redirects=False
    )
    assert callback.status_code == 200
    assert "location" not in callback.headers
    assert callback.headers["cache-control"] == "no-store"
    # CLI flow mints no web session.
    assert callback.cookies.get(SESSION_COOKIE) is None
    code = _code_from_page(callback.text)

    exchanged = _exchange(client, code, verifier)
    assert exchanged.status_code == 200
    assert exchanged.json()["device_name"] == "myhost"


def test_exchange_normalizes_code(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    verifier, challenge = _pkce_pair()
    params = {"code_challenge": challenge, "device_name": "d"}
    approved = client.post("/auth/cli/start", data=params)
    code = _code_from_page(approved.text)

    # Lowercased, hyphen-stripped, whitespace-padded input still exchanges.
    mangled = " " + code.lower().replace("-", " ") + " "
    assert _exchange(client, mangled, verifier).status_code == 200


def test_exchange_replay_fails(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    verifier, challenge = _pkce_pair()
    params = {"code_challenge": challenge, "device_name": "d"}
    approved = client.post("/auth/cli/start", data=params)
    code = _code_from_page(approved.text)

    assert _exchange(client, code, verifier).status_code == 200
    replay = _exchange(client, code, verifier)
    assert replay.status_code == 400
    assert replay.json()["detail"] == "invalid code"


def test_exchange_wrong_verifier_fails_and_mints_nothing(
    api_module, monkeypatch, fresh_db
):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    _, challenge = _pkce_pair()
    params = {"code_challenge": challenge, "device_name": "d"}
    approved = client.post("/auth/cli/start", data=params)
    code = _code_from_page(approved.text)

    before = len(_token_rows(fresh_db))
    response = _exchange(client, code, secrets.token_urlsafe(48))
    assert response.status_code == 400
    assert len(_token_rows(fresh_db)) == before  # no rows on failed exchange


def test_exchange_expired_code_fails(api_module, monkeypatch, fresh_db, isolated_home):

    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    _, challenge = _pkce_pair()
    params = {"code_challenge": challenge, "device_name": "d"}
    approved = client.post("/auth/cli/start", data=params)
    code = _code_from_page(approved.text)

    from src.shared_state import get_shared_state

    get_shared_state().set(
        _routes_module().auth_google.CLI_CODE_NAMESPACE, code.replace("-", ""), {}, -1
    )

    assert _exchange(client, code, "anything").status_code == 400


def test_exchange_unknown_code_fails(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    assert _exchange(client, "no-such-code", "v").status_code == 400


def test_exchange_missing_fields_rejected(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    # installation_key is required, and the rejection never echoes the secret.
    missing = client.post(
        "/auth/cli/exchange",
        json={"code": "ABC", "code_verifier": "xyz"},
    )
    assert missing.status_code == 422
    assert "installation_key" in missing.text
    assert "ABC" not in missing.text
    # Present but empty code fields are the handler's 400.
    assert (
        client.post(
            "/auth/cli/exchange",
            json={"code": "", "code_verifier": "", "installation_key": "a" * 64},
        ).status_code
        == 400
    )


def test_malformed_client_fields_422_and_leave_the_code_unusable(
    api_module, monkeypatch, fresh_db
):
    # A rejected client_version must not consume the one-time code, and must
    # not answer 400 — the CLI retries 400 with an identical body three times.
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    verifier, challenge = _pkce_pair()
    approved = client.post(
        "/auth/cli/start",
        data={"code_challenge": challenge, "device_name": "d"},
    )
    code = _code_from_page(approved.text)

    rejected = _exchange(
        client,
        code,
        verifier,
        installation_key="a" * 64,
        client_version="0.1.0-rc1",
    )
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "invalid client_version"

    # Code survives the rejection: a corrected retry still redeems it.
    assert (
        _exchange(
            client,
            code,
            verifier,
            installation_key="a" * 64,
            client_version="0.1.180",
        ).status_code
        == 200
    )


# -------------------------------------------------------- revoke-and-remint


def test_relogin_keeps_running_agents_ingest_token(api_module, monkeypatch, fresh_db):
    from src.auth.tokens import resolve_token

    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    first = _approve_and_exchange(client, "laptop", installation_key="a" * 64)
    assert first.status_code == 200
    first_tokens = first.json()
    # A running agent retains the header it read at startup.
    agent = TestClient(
        api_module.app,
        headers={"x-tokenage-token": first_tokens["ingest_token"]},
    )
    assert agent.post("/otlp/v1/logs", json={}).status_code == 200

    second = _approve_and_exchange(
        client,
        "renamed-laptop",
        installation_key="a" * 64,
        ingest_token=first_tokens["ingest_token"],
    )
    assert second.status_code == 200
    second_tokens = second.json()
    assert second_tokens["device_id"] == first_tokens["device_id"]
    assert second_tokens["ingest_token"] == first_tokens["ingest_token"]
    assert second_tokens["cli_token"] != first_tokens["cli_token"]
    assert resolve_token(first_tokens["cli_token"]) is None
    assert resolve_token(second_tokens["cli_token"]) is not None
    assert agent.post("/otlp/v1/logs", json={}).status_code == 200
    # Keeping a token creates no duplicate ingest row and still allows revocation.
    assert sum(kind == "ingest" for kind, *_ in _token_rows(fresh_db)) == 1
    assert (
        client.post(f"/auth/devices/{first_tokens['device_id']}/revoke").status_code
        == 204
    )
    assert agent.post("/otlp/v1/logs", json={}).status_code == 401


@pytest.mark.parametrize("revoked", ["token", "device"])
def test_relogin_does_not_keep_revoked_ingest_credentials(
    api_module, monkeypatch, fresh_db, revoked
):
    from src.auth.tokens import hash_token, resolve_token

    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    first = _approve_and_exchange(client, "laptop", installation_key="a" * 64).json()
    engine = fresh_db.database_module.get_engine(fresh_db.db_path)
    with engine.begin() as conn:
        if revoked == "token":
            conn.execute(
                text("UPDATE auth_tokens SET revoked_at = 1 WHERE token_hash = :hash"),
                {"hash": hash_token(first["ingest_token"])},
            )
        else:
            # Leave the token active to prove the device check happens before
            # login clears its revocation, independently of token revocation.
            conn.execute(
                text("UPDATE devices SET revoked_at = 1 WHERE id = :id"),
                {"id": first["device_id"]},
            )
    second = _approve_and_exchange(
        client,
        "laptop",
        installation_key="a" * 64,
        ingest_token=first["ingest_token"],
    )
    assert second.status_code == 200
    assert second.json()["device_id"] == first["device_id"]
    assert second.json()["ingest_token"] != first["ingest_token"]
    assert resolve_token(first["ingest_token"]) is None
    assert resolve_token(first["cli_token"]) is None
    assert resolve_token(second.json()["cli_token"]) is not None
    assert resolve_token(second.json()["ingest_token"]) is not None


@pytest.mark.parametrize(
    "candidate", ["other_device", "other_user", "other_cli", "cli", "unknown"]
)
def test_relogin_rejects_foreign_or_wrong_kind_ingest_token(
    api_module, monkeypatch, fresh_db, candidate
):
    from src.auth.tokens import mint_token, resolve_token

    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    first = _approve_and_exchange(client, "laptop", installation_key="a" * 64).json()
    if candidate in ("other_device", "other_cli"):
        other = _approve_and_exchange(client, "other", installation_key="b" * 64).json()
        supplied = other["cli_token" if candidate == "other_cli" else "ingest_token"]
    elif candidate == "other_user":
        supplied, _ = mint_token("b@example.com", kind="ingest")
    elif candidate == "cli":
        supplied = first["cli_token"]
    else:
        supplied = "unknown-token"

    second = _approve_and_exchange(
        client, "laptop", installation_key="a" * 64, ingest_token=supplied
    )
    assert second.status_code == 200
    assert second.json()["ingest_token"] not in (supplied, first["ingest_token"])
    assert resolve_token(first["cli_token"]) is None
    assert resolve_token(first["ingest_token"]) is None
    assert resolve_token(second.json()["cli_token"]) is not None
    assert resolve_token(second.json()["ingest_token"]) is not None
    if candidate in ("other_device", "other_user", "other_cli"):
        assert resolve_token(supplied) is not None
        if candidate in ("other_device", "other_cli"):
            assert resolve_token(other["cli_token"]) is not None
            assert resolve_token(other["ingest_token"]) is not None


@pytest.mark.parametrize(
    ("invalid_fields", "expected_status"),
    [
        ({"ingest_token": "secret-ingest-" * 100}, 422),
        ({"ingest_token": {"token": "secret-ingest"}}, 422),
        ({"ingest_token": ["secret-ingest"]}, 422),
        ({"client_version": "invalid"}, 422),
        ({"installation_key": None}, 422),
        ({"code": "x" * 257}, 422),
        ({"code_verifier": None}, 400),
    ],
)
def test_exchange_validation_never_echoes_ingest_token(
    api_module, monkeypatch, fresh_db, invalid_fields, expected_status
):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    body = {
        "code": "code",
        "code_verifier": "verifier",
        "installation_key": "a" * 64,
        "ingest_token": "secret-ingest",
        **invalid_fields,
    }
    response = client.post("/auth/cli/exchange", json=body)
    assert response.status_code == expected_status
    assert "secret-ingest" not in response.text


@pytest.mark.parametrize(
    "ingest_token", ["\ud800", "\u00e9", "token\n", "\x00", "\x7f"]
)
def test_invalid_ingest_token_422_preserves_cli_code(
    api_module, monkeypatch, fresh_db, ingest_token
):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    first = _approve_and_exchange(client, "laptop", installation_key="a" * 64)
    assert first.status_code == 200
    verifier, challenge = _pkce_pair()
    approved = client.post(
        "/auth/cli/start",
        data={"code_challenge": challenge, "device_name": "laptop"},
    )
    code = _code_from_page(approved.text)
    body = {
        "code": code,
        "code_verifier": verifier,
        "installation_key": "a" * 64,
        "ingest_token": ingest_token,
    }
    # Escape the surrogate in JSON so the request reaches server validation.
    rejected = client.post(
        "/auth/cli/exchange",
        content=json.dumps(body),
        headers={"content-type": "application/json"},
    )
    assert rejected.status_code == 422
    assert rejected.json() == {"detail": "invalid exchange request"}

    body["ingest_token"] = first.json()["ingest_token"]
    retried = client.post("/auth/cli/exchange", json=body)
    assert retried.status_code == 200
    assert retried.json()["ingest_token"] == first.json()["ingest_token"]


def test_installed_machine_relogin_rotates_both_tokens_and_revoke_stops_ingest(
    api_module, otlp_module, monkeypatch, fresh_db
):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    installation_key = "a" * 64
    first = _approve_and_exchange(
        client,
        "laptop",
        installation_key=installation_key,
        client_version="0.1.180",
        client_commit="b" * 40,
    )
    assert first.status_code == 200
    first_tokens = first.json()
    device_id = first_tokens["device_id"]
    assert device_id

    second = _approve_and_exchange(
        client,
        "renamed-laptop",
        installation_key=installation_key,
        device_id=device_id,
        client_version="0.1.181",
        client_commit="c" * 40,
    )
    assert second.status_code == 200
    second_tokens = second.json()
    assert second_tokens["device_id"] == device_id
    from src.auth.tokens import resolve_token

    assert resolve_token(first_tokens["cli_token"]) is None
    assert resolve_token(first_tokens["ingest_token"]) is None
    assert resolve_token(second_tokens["cli_token"]) is not None
    assert resolve_token(second_tokens["ingest_token"]) is not None

    devices = client.get("/auth/devices").json()["devices"]
    machine = [row for row in devices if row["kind"] == "client"]
    assert len(machine) == 1
    assert machine[0]["id"] == device_id
    assert machine[0]["device_name"] == "renamed-laptop"
    assert machine[0]["client_version"] == "0.1.181"
    assert machine[0]["client_commit"] == "c" * 40

    assert client.post(f"/auth/devices/{device_id}/revoke").status_code == 204
    assert resolve_token(second_tokens["cli_token"]) is None
    assert resolve_token(second_tokens["ingest_token"]) is None
    otlp_client = TestClient(otlp_module.app)
    rejected = otlp_client.post(
        "/v1/logs",
        json={},
        headers={"x-tokenage-token": second_tokens["ingest_token"]},
    )
    drain()
    assert rejected.status_code == 401


def test_same_hostname_distinct_installations(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    from src.auth.tokens import resolve_token

    first = _approve_and_exchange(client, "laptop", installation_key="a" * 64)
    second = _approve_and_exchange(client, "laptop", installation_key="b" * 64)
    assert first.status_code == second.status_code == 200
    assert first.json()["device_id"] != second.json()["device_id"]
    # A second installation never revokes the first one's credentials.
    assert resolve_token(first.json()["cli_token"]) is not None
    assert resolve_token(first.json()["ingest_token"]) is not None
    machines = [
        row
        for row in client.get("/auth/devices").json()["devices"]
        if row["kind"] == "client"
    ]
    assert len(machines) == 2
    assert (
        client.post(f"/auth/devices/{first.json()['device_id']}/revoke").status_code
        == 204
    )
    assert resolve_token(second.json()["ingest_token"]) is not None
    assert resolve_token(first.json()["ingest_token"]) is None


def test_installation_key_is_scoped_to_user_and_cross_user_revoke_is_404(
    api_module, monkeypatch, fresh_db
):
    _enable_auth(monkeypatch)
    first_client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, first_client, email="a@example.com")
    first = _approve_and_exchange(
        first_client, "shared-hostname", installation_key="a" * 64
    )
    assert first.status_code == 200

    second_client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, second_client, email="b@example.com")
    second = _approve_and_exchange(
        second_client,
        "shared-hostname",
        installation_key="a" * 64,
        device_id=first.json()["device_id"],
    )
    assert second.status_code == 200
    assert second.json()["device_id"] != first.json()["device_id"]
    assert (
        second_client.post(
            f"/auth/devices/{first.json()['device_id']}/revoke"
        ).status_code
        == 404
    )
    from src.auth.tokens import resolve_token

    assert resolve_token(first.json()["ingest_token"]) is not None


def test_exchange_creates_device_pair_and_leaves_unlinked_tokens_alone(
    api_module, monkeypatch, fresh_db
):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)

    tokens = _routes_module().mint_token
    tokens("a@example.com", kind="cli", device_name="myhost")
    tokens("a@example.com", kind="ingest", device_name="myhost")
    tokens("a@example.com", kind="cli", device_name="otherhost")

    verifier, challenge = _pkce_pair()
    params = {
        "code_challenge": challenge,
        "device_name": "myhost",
    }
    approved = client.post("/auth/cli/start", data=params)
    code = _code_from_page(approved.text)
    assert _exchange(client, code, verifier).status_code == 200

    rows = {
        (kind, device, linked): revoked is None
        for kind, device, linked, revoked in _token_rows(fresh_db)
    }
    # The exchange registered a device: linked cli + ingest pair.
    assert rows[("cli", "myhost", True)]
    assert rows[("ingest", "myhost", True)]
    # Operator-minted cli tokens are untouched by client logins (minted ingest
    # tokens are device-bound, so they are not "unlinked").
    assert rows[("cli", "myhost", False)]
    assert rows[("cli", "otherhost", False)]
    assert rows[("web", "browser", False)]


# ------------------------------------------------------------- validation


def test_start_validation_rejects_bad_params(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _, challenge = _pkce_pair()
    ok = {"code_challenge": challenge, "device_name": "d"}

    short_challenge = {**ok, "code_challenge": "tooshort"}
    assert client.get("/auth/cli/start", params=short_challenge).status_code == 422
    missing = {k: v for k, v in ok.items() if k != "code_challenge"}
    assert client.get("/auth/cli/start", params=missing).status_code == 422


def test_start_google_path_503_without_credentials(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch, client_id="", client_secret="")
    client = TestClient(api_module.app)
    response = client.get("/auth/cli/start", params=_start_params())
    assert response.status_code == 503


def test_gate_allows_unauthenticated_cli_start(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    _mock_google_flow(api_module, monkeypatch)
    client = TestClient(api_module.app)
    # No cookie: the gate must let the request reach the route (302 to
    # Google, not 401 login-required).
    response = client.get(
        "/auth/cli/start", params=_start_params(), follow_redirects=False
    )
    assert response.status_code == 302
    assert response.headers["location"].startswith("https://accounts.google.com/")


# ---------------------------------------------------------- code store unit


def test_cli_code_store_roundtrip_and_single_use(api_module, isolated_home):
    auth_google = _routes_module().auth_google
    auth_google.store_cli_code("c1", {"user_id": "u", "code_challenge": "x"})
    entry = auth_google.pop_cli_code("c1")
    assert entry is not None
    assert entry["user_id"] == "u"
    assert auth_google.pop_cli_code("c1") is None


def test_cli_code_store_rejects_expired(api_module, isolated_home):

    auth_google = _routes_module().auth_google
    auth_google.store_cli_code("old", {"user_id": "u"})
    from src.shared_state import get_shared_state

    get_shared_state().set(auth_google.CLI_CODE_NAMESPACE, "old", {}, -1)
    assert auth_google.pop_cli_code("old") is None


def test_cli_code_store_caps_pending_entries(api_module, isolated_home, monkeypatch):
    auth_google = _routes_module().auth_google
    monkeypatch.setattr(auth_google, "MAX_PENDING_CLI_CODES", 3)
    for i in range(4):
        auth_google.store_cli_code(f"c{i}", {"user_id": "u"})

    assert auth_google.pop_cli_code("c0") is None
    for i in range(1, 4):
        assert auth_google.pop_cli_code(f"c{i}") is not None


@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("/auth/cli/exchange", "application/json"),
        ("/auth/cli/start", "multipart/form-data; boundary=x"),
    ],
)
@pytest.mark.parametrize("declared", [True, False])
def test_unauthenticated_body_is_capped_before_routing(
    api_module, monkeypatch, path, content_type, declared
):
    from src.config.app import CONFIG

    monkeypatch.setitem(CONFIG, "otlp", {"max_body_bytes": 128})
    body = b"x" * 129 if declared else iter([b"x" * 64, b"x" * 65])
    response = TestClient(api_module.app).post(
        path, content=body, headers={"content-type": content_type}
    )
    assert response.status_code == 413


# A valid multipart body: the parser reads it in chunks, so the cap is only
# reached once the second chunk arrives.
_MULTIPART_BODY = (
    b'--x\r\nContent-Disposition: form-data; name="code_challenge"\r\n\r\n'
    + b"x" * 100
    + b"\r\n--x--\r\n"
)


@pytest.mark.parametrize(
    ("path", "content_type", "body"),
    [
        ("/auth/cli/exchange", "application/json", b"x" * 129),
        ("/auth/cli/start", "multipart/form-data; boundary=x", _MULTIPART_BODY),
    ],
)
def test_unauthenticated_chunked_body_is_capped_before_routing(
    api_module, monkeypatch, path, content_type, body
):
    """Two ASGI messages, each under the cap: the byte count is cumulative."""
    from src.config.app import CONFIG

    monkeypatch.setitem(CONFIG, "otlp", {"max_body_bytes": 128})
    half = len(body) // 2
    headers = {"content-type": content_type}
    assert asgi_post(api_module.app, path, [body[:half], body[half:]], headers) == 413


def test_owner_cli_approvals_spend_no_signin_budget(api_module, monkeypatch):
    import src.config.app

    monkeypatch.setitem(src.config.app.CONFIG["rate_limits"], "signin_per_minute", 1)
    client = TestClient(api_module.app)
    for _ in range(3):
        response = client.post("/auth/cli/start", data={"code_challenge": "a" * 43})
        assert response.status_code == 200


def test_user_revoke_kills_approved_codes_and_devices(
    api_module, monkeypatch, fresh_db
):
    from src.auth.tokens import list_user_devices, revoke_user_tokens

    _enable_auth(monkeypatch)
    victim = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, victim)
    installed = _approve_and_exchange(victim, "laptop")
    assert installed.status_code == 200
    verifier, challenge = _pkce_pair()
    pending = victim.post("/auth/cli/start", data={"code_challenge": challenge})
    other = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, other, email="b@example.com")
    other_verifier, other_challenge = _pkce_pair()
    other_pending = other.post(
        "/auth/cli/start", data={"code_challenge": other_challenge}
    )

    assert revoke_user_tokens("a@example.com") == 3
    user_id = installed.json()["user"]["id"]
    assert list_user_devices(user_id) == []
    tokens_before = len(_token_rows(fresh_db))
    assert _exchange(victim, _code_from_page(pending.text), verifier).status_code == 400
    assert len(_token_rows(fresh_db)) == tokens_before
    assert (
        _exchange(other, _code_from_page(other_pending.text), other_verifier)
    ).status_code == 200


def test_exchange_applies_current_email_policy(api_module, monkeypatch, fresh_db):
    import src.config.app
    from src.auth.tokens import get_local_owner

    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    verifier, challenge = _pkce_pair()
    pending = client.post("/auth/cli/start", data={"code_challenge": challenge})
    src.config.app.CONFIG["auth"]["allowlist"] = ["b@example.com"]
    tokens_before = len(_token_rows(fresh_db))
    response = _exchange(client, _code_from_page(pending.text), verifier)
    assert response.status_code == 403
    assert len(_token_rows(fresh_db)) == tokens_before
    # A local-owner code left over from the local provider is refused too.
    src.config.app.CONFIG["auth"]["allowlist"] = []
    _routes_module().auth_google.store_cli_code(
        "OWNERCODE", {"user_id": get_local_owner().id, "code_challenge": challenge}
    )
    assert _exchange(client, "OWNERCODE", verifier).status_code == 403


def _google_cli_code(client, challenge):
    """Run the Google CLI flow without a web session: the code has no approver."""
    start = client.get(
        "/auth/cli/start", params={"code_challenge": challenge}, follow_redirects=False
    )
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(
        f"/auth/google/callback?code=the-code&state={state}", follow_redirects=False
    )
    assert callback.status_code == 200
    return _code_from_page(callback.text)


def test_user_revoke_refuses_codes_without_an_approver(
    api_module, monkeypatch, fresh_db
):
    from src.auth.tokens import revoke_user_tokens

    _enable_auth(monkeypatch)
    _mock_google_flow(api_module, monkeypatch)
    client = TestClient(api_module.app)
    verifier, challenge = _pkce_pair()
    code = _google_cli_code(client, challenge)

    revoke_user_tokens("a@example.com")
    tokens_before = len(_token_rows(fresh_db))
    assert _exchange(client, code, verifier).status_code == 400
    assert len(_token_rows(fresh_db)) == tokens_before
    # A fresh sign-in after the revoke works.
    verifier, challenge = _pkce_pair()
    fresh = _exchange(client, _google_cli_code(client, challenge), verifier)
    assert fresh.status_code == 200


def test_owner_revoke_refuses_pending_loopback_approval(api_module, fresh_db):
    from src.auth.tokens import revoke_user_tokens

    client = TestClient(api_module.app)
    verifier, challenge = _pkce_pair()
    pending = client.post("/auth/cli/start", data={"code_challenge": challenge})
    assert pending.status_code == 200

    revoke_user_tokens("owner@localhost")
    assert _exchange(client, _code_from_page(pending.text), verifier).status_code == 400
    assert _approve_and_exchange(client, "laptop").status_code == 200


def test_code_approved_before_device_revoke_cannot_reactivate_it(api_module, fresh_db):
    from src.auth.tokens import get_local_owner, list_user_devices

    client = TestClient(api_module.app)  # loopback owner: no approver token
    key = "k" * 64
    device_id = _approve_and_exchange(client, "laptop", installation_key=key).json()[
        "device_id"
    ]
    verifier, challenge = _pkce_pair()
    stale = client.post("/auth/cli/start", data={"code_challenge": challenge})
    assert client.post(f"/auth/devices/{device_id}/revoke").status_code == 204

    response = _exchange(
        client, _code_from_page(stale.text), verifier, installation_key=key
    )
    assert response.status_code == 400
    assert list_user_devices(get_local_owner().id) == []
    # A fresh approval still brings the machine back.
    again = _approve_and_exchange(client, "laptop", installation_key=key)
    assert again.json()["device_id"] == device_id


def test_revoke_during_exchange_waits_and_revokes_what_it_minted(
    api_module, monkeypatch, fresh_db
):
    import threading

    from src.auth import tokens

    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    verifier, challenge = _pkce_pair()
    approved = client.post("/auth/cli/start", data={"code_challenge": challenge})
    revoker = threading.Thread(
        target=tokens.revoke_user_tokens, args=("a@example.com",)
    )
    blocked = []
    original = tokens.email_policy_allows

    def checks_passed_then_revoke(email):
        # Inside the mint transaction, after the epoch and approver checks.
        if revoker.ident is None:
            revoker.start()
            revoker.join(0.3)
            blocked.append(revoker.is_alive())
        return original(email)

    monkeypatch.setattr(tokens, "email_policy_allows", checks_passed_then_revoke)
    response = _exchange(client, _code_from_page(approved.text), verifier)
    revoker.join(10)

    assert blocked == [True]  # the revoke waited for the user lock
    assert response.status_code == 200
    assert tokens.resolve_token(response.json()["cli_token"]) is None
    assert tokens.resolve_token(response.json()["ingest_token"]) is None


def test_cli_approvals_are_budgeted_per_user(api_module, monkeypatch, fresh_db):
    _enable_auth(monkeypatch)
    client = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, client)
    for _ in range(10):
        approved = client.post("/auth/cli/start", data={"code_challenge": "a" * 43})
        assert approved.status_code == 200
    limited = client.post("/auth/cli/start", data={"code_challenge": "a" * 43})
    assert limited.status_code == 429
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    other = TestClient(api_module.app)
    _web_login(api_module, monkeypatch, other, email="b@example.com")
    assert (
        other.post("/auth/cli/start", data={"code_challenge": "a" * 43})
    ).status_code == 200


def test_google_cli_codes_spend_the_approve_budget(api_module, monkeypatch, fresh_db):
    """The Google flow must not hand out codes past the per-user budget."""
    _enable_auth(monkeypatch)
    _mock_google_flow(api_module, monkeypatch)
    client = TestClient(api_module.app)
    for _ in range(10):
        _, challenge = _pkce_pair()
        assert _google_cli_code(client, challenge)
    _, challenge = _pkce_pair()
    start = client.get(
        "/auth/cli/start", params={"code_challenge": challenge}, follow_redirects=False
    )
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    limited = client.get(
        f"/auth/google/callback?code=the-code&state={state}", follow_redirects=False
    )
    assert limited.status_code == 429
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    assert "text/html" in limited.headers["content-type"]
    assert "Too many login attempts" in limited.text
    assert "tokenage login" in limited.text
    assert OAUTH_STATE_COOKIE in limited.headers["set-cookie"]
    assert client.cookies.get(OAUTH_STATE_COOKIE) is None
