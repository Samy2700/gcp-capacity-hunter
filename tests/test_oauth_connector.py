import base64
import hashlib
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
import pytest

from gpu_hunter_mcp import mcp_server
from gpu_hunter_mcp.oauth_provider import (
    OAuthStore,
    _validate_ssrf_safe_https_url,
    clear_auth_caches,
    get_internal_bridge_secret,
    set_oauth_store,
    verify_bearer_token,
)
from gpu_hunter_mcp.web_app import app


def _make_pkce() -> tuple[str, str]:
    verifier = "a" * 64
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _extract_csrf(html_text: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert match is not None, "CSRF token not found in HTML form"
    return match.group(1)


class _FakeFirestoreStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    def list_requests(self, owner_email: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        self.calls.append(("list_requests", owner_email))
        return [{"request_id": "req-1", "owner_email": owner_email, "status": "AWAITING_APPROVAL"}]


@pytest.fixture(scope="module")
def client() -> TestClient:
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_env_and_stores(monkeypatch: pytest.MonkeyPatch, client: TestClient):
    for var in (
        "MCP_AUTH_MODE",
        "MCP_OAUTH_PASSCODE",
        "MCP_ALLOWED_EMAILS",
        "DEFAULT_USER_EMAIL",
        "PUBLIC_BASE_URL",
        "MCP_SESSION_SECRET",
        "OIDC_ISSUER_URL",
        "OIDC_CLIENT_ID",
        "OIDC_CLIENT_SECRET",
        "OIDC_ALLOWED_DOMAINS",
        "TRUSTED_GATEWAY_SA_EMAIL",
        "MCP_STATIC_CLIENT_ID",
        "MCP_STATIC_CLIENT_SECRET",
        "MCP_STATIC_REDIRECT_URIS",
    ):
        monkeypatch.delenv(var, raising=False)

    clear_auth_caches()
    client.cookies.clear()
    mem_store = OAuthStore(use_memory=True)
    set_oauth_store(mem_store)
    orig_mcp_store = mcp_server._store
    yield mem_store
    clear_auth_caches()
    client.cookies.clear()
    set_oauth_store(None)
    mcp_server._store = orig_mcp_store


def _enable_oauth(monkeypatch: pytest.MonkeyPatch, allowed: str = "alice@example.com") -> None:
    monkeypatch.setenv("MCP_AUTH_MODE", "oauth")
    monkeypatch.setenv("MCP_OAUTH_PASSCODE", "super-secret-passcode-123")
    monkeypatch.setenv("MCP_ALLOWED_EMAILS", allowed)
    monkeypatch.setenv("DEFAULT_USER_EMAIL", "alice@example.com")


def _register_and_authorize(
    client: TestClient,
    *,
    email: str = "alice@example.com",
    passcode: str = "super-secret-passcode-123",
    redirect_uri: str = "https://claude.ai/api/mcp/auth_callback",
    state: str = "xyz-state",
) -> tuple[str, str, str]:
    reg = client.post(
        "/oauth/register",
        json={
            "client_name": "Claude Web",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        },
    )
    assert reg.status_code == 201
    client_id = reg.json()["client_id"]

    verifier, challenge = _make_pkce()
    auth_params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp:tools",
    }
    get_auth = client.get("/oauth/authorize", params=auth_params)
    assert get_auth.status_code == 200
    csrf = _extract_csrf(get_auth.text)

    post_auth = client.post(
        "/oauth/authorize",
        data={
            **auth_params,
            "csrf_token": csrf,
            "email": email,
            "passcode": passcode,
            "action": "approve",
        },
        follow_redirects=False,
    )
    assert post_auth.status_code == 302
    loc = post_auth.headers["location"]
    qs = parse_qs(urlparse(loc).query)
    assert qs["state"] == [state]
    return client_id, qs["code"][0], verifier


def test_iam_mode_backwards_compatibility(client: TestClient) -> None:
    assert client.get("/healthz").status_code == 200
    root = client.get("/")
    assert root.status_code == 200
    assert "Capacity Hunter" in root.text

    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["auth_mode"] == "iam"


def test_oauth_mode_unauthenticated_challenges(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_oauth(monkeypatch)
    assert client.get("/healthz").status_code == 200

    root = client.get("/", follow_redirects=False)
    assert root.status_code == 302
    assert root.headers["location"] == "/login"

    api_me = client.get("/api/me")
    assert api_me.status_code == 401

    r_no_slash = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        headers={"Origin": "https://claude.ai"},
    )
    assert r_no_slash.status_code == 401
    assert 'resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"' in r_no_slash.headers["www-authenticate"]
    assert "WWW-Authenticate" in r_no_slash.headers.get("access-control-expose-headers", "")

    r_slash = client.post(
        "/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert r_slash.status_code == 401
    assert 'resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp/"' in r_slash.headers["www-authenticate"]


def test_discovery_metadata_respects_forwarded_headers(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_oauth(monkeypatch)
    headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "demo.run.app"}
    prm = client.get("/.well-known/oauth-protected-resource/mcp", headers=headers)
    assert prm.status_code == 200
    assert prm.json()["resource"] == "https://demo.run.app/mcp"
    assert prm.json()["authorization_servers"] == ["https://demo.run.app"]

    prm_slash = client.get("/.well-known/oauth-protected-resource/mcp/", headers=headers)
    assert prm_slash.status_code == 200
    assert prm_slash.json()["resource"] == "https://demo.run.app/mcp/"

    asm = client.get("/.well-known/oauth-authorization-server", headers=headers)
    assert asm.status_code == 200
    data = asm.json()
    assert data["issuer"] == "https://demo.run.app"
    assert data["authorization_endpoint"] == "https://demo.run.app/oauth/authorize"
    assert data["token_endpoint"] == "https://demo.run.app/oauth/token"
    assert data["registration_endpoint"] == "https://demo.run.app/oauth/register"
    assert data["code_challenge_methods_supported"] == ["S256"]

    assert client.get("/.well-known/openid-configuration", headers=headers).status_code == 200


def test_dcr_validation(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_oauth(monkeypatch)
    ok = client.post(
        "/oauth/register",
        json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback", "http://localhost:8765/cb"]},
    )
    assert ok.status_code == 201
    assert ok.json()["client_id"].startswith("mcp_")

    bad_http = client.post("/oauth/register", json={"redirect_uris": ["http://evil.example.com/cb"]})
    assert bad_http.status_code == 400

    bad_frag = client.post("/oauth/register", json={"redirect_uris": ["https://claude.ai/cb#frag"]})
    assert bad_frag.status_code == 400

    empty = client.post("/oauth/register", json={"redirect_uris": []})
    assert empty.status_code == 400


def test_oauth_consent_validation_pkce_and_single_use(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_oauth(monkeypatch, allowed="alice@example.com")
    reg = client.post(
        "/oauth/register",
        json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]},
    )
    client_id = reg.json()["client_id"]
    verifier, challenge = _make_pkce()
    auth_params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "state": "s1",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp:tools",
    }

    csrf = _extract_csrf(client.get("/oauth/authorize", params=auth_params).text)

    # Wrong passcode -> 401
    bad_pass = client.post(
        "/oauth/authorize",
        data={**auth_params, "csrf_token": csrf, "email": "alice@example.com", "passcode": "wrong", "action": "approve"},
    )
    assert bad_pass.status_code == 401

    # Disallowed email -> 403
    csrf = _extract_csrf(bad_pass.text)
    bad_email = client.post(
        "/oauth/authorize",
        data={**auth_params, "csrf_token": csrf, "email": "bob@attacker.com", "passcode": "super-secret-passcode-123", "action": "approve"},
    )
    assert bad_email.status_code == 403

    # User deny -> 302 error=access_denied
    csrf = _extract_csrf(bad_email.text)
    denied = client.post(
        "/oauth/authorize",
        data={**auth_params, "csrf_token": csrf, "action": "deny"},
        follow_redirects=False,
    )
    assert denied.status_code == 302
    assert "error=access_denied" in denied.headers["location"]

    # Valid approval, then wrong PKCE verifier -> 400 and code is consumed
    _, code, _ = _register_and_authorize(client)
    bad_tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": client_id,
            "code_verifier": "b" * 64,
        },
    )
    assert bad_tok.status_code == 400
    assert bad_tok.json()["error"] == "invalid_grant"

    # Valid authorization + exchange, then replay of same code rejected
    cid, valid_code, valid_verifier = _register_and_authorize(client)
    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": valid_code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": cid,
            "code_verifier": valid_verifier,
        },
    )
    assert tok.status_code == 200
    assert tok.headers["cache-control"] == "no-store"
    assert tok.json()["token_type"] == "Bearer"
    assert tok.json()["access_token"].startswith("gh_at_")
    assert tok.json()["refresh_token"].startswith("gh_rt_")

    replay = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": valid_code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": cid,
            "code_verifier": valid_verifier,
        },
    )
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_mcp_rpc_over_both_paths_and_refresh_and_owner_enforcement(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_oauth(monkeypatch, allowed="alice@example.com")
    fake_store = _FakeFirestoreStore()
    mcp_server._store = fake_store

    cid, code, verifier = _register_and_authorize(client)
    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": cid,
            "code_verifier": verifier,
        },
    ).json()

    access_token = tok["access_token"]
    refresh_token = tok["refresh_token"]

    for mcp_path in ("/mcp", "/mcp/"):
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_resp = client.post(
            mcp_path,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        assert init_resp.json()["result"]["serverInfo"]["name"] == "Capacity-Hunter"

        list_resp = client.post(
            mcp_path,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert tool_names == {
            "hunt_gpu_capacity",
            "check_future_capacity",
            "list_recent_hunts",
            "propose_gpu_provisioning",
            "list_my_requests",
            "approve_gpu_request",
            "decline_gpu_request",
            "delete_gpu_request",
        }

    # Verify server-side identity enforcement overrides spoofed owner_email
    call_resp = client.post(
        "/mcp/",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "list_my_requests",
                "arguments": {"owner_email": "spoofed@attacker.com"},
            },
        },
    )
    assert call_resp.status_code == 200
    assert fake_store.calls[-1] == ("list_requests", "alice@example.com")

    # Refresh token rotation
    refreshed = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": cid,
        },
    )
    assert refreshed.status_code == 200
    new_at = refreshed.json()["access_token"]
    new_rt = refreshed.json()["refresh_token"]
    assert new_rt != refresh_token

    # Old refresh token must no longer work
    old_retry = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": cid,
        },
    )
    assert old_retry.status_code == 400

    # New access token works on /mcp
    ok_new = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {new_at}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
    )
    assert ok_new.status_code == 200


def test_web_login_cookie_internal_bridge_and_google_oidc(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_oauth(monkeypatch, allowed="alice@example.com")

    login_page = client.get("/login")
    assert login_page.status_code == 200
    csrf = _extract_csrf(login_page.text)

    bad_login = client.post(
        "/login",
        data={"csrf_token": csrf, "email": "alice@example.com", "passcode": "wrong"},
    )
    assert bad_login.status_code == 401

    csrf = _extract_csrf(bad_login.text)
    good_login = client.post(
        "/login",
        data={"csrf_token": csrf, "email": "alice@example.com", "passcode": "super-secret-passcode-123"},
        follow_redirects=False,
    )
    assert good_login.status_code == 303
    assert good_login.headers["location"] == "/"

    assert client.get("/").status_code == 200
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["email"] == "alice@example.com"
    assert me.json()["auth_mode"] == "oauth"

    # Internal bridge header grants access on loopback/testclient, invalid bridge token does not
    ok_bridge = client.post(
        "/mcp",
        headers={
            "X-Internal-Bridge-Token": get_internal_bridge_secret(),
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}},
    )
    assert ok_bridge.status_code == 200

    bad_bridge = client.post(
        "/mcp",
        headers={
            "X-Internal-Bridge-Token": "wrong-secret",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
    )
    assert bad_bridge.status_code == 401

    # Verify Google OIDC fallback for desktop_proxy.py
    monkeypatch.setattr(
        "gpu_hunter_mcp.oauth_provider.google_id_token.verify_oauth2_token",
        lambda token, req: {
            "iss": "https://accounts.google.com",
            "email": "alice@example.com",
            "email_verified": True,
            "aud": "test-aud",
        },
    )
    info = verify_bearer_token("header.payload.sig")
    assert info is not None
    assert info["email"] == "alice@example.com"
    assert info["auth_method"] == "google_oidc"


def test_enterprise_oidc_sso_flow_domain_lock_and_web_login(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_AUTH_MODE", "oauth")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://capacity-hunter-gw.ew.gateway.dev")
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://accounts.google.com")
    monkeypatch.setenv("OIDC_CLIENT_ID", "google-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "google-client-secret-xyz")
    monkeypatch.setenv("OIDC_ALLOWED_DOMAINS", "corp.example.com")

    # Discovery advertises CIMD, RFC 9207 iss, revocation, and offline_access
    as_meta = client.get("/.well-known/oauth-authorization-server").json()
    assert as_meta["issuer"] == "https://capacity-hunter-gw.ew.gateway.dev"
    assert as_meta["client_id_metadata_document_supported"] is True
    assert as_meta["authorization_response_iss_parameter_supported"] is True
    assert as_meta["revocation_endpoint"] == "https://capacity-hunter-gw.ew.gateway.dev/oauth/revoke"
    assert "offline_access" in as_meta["scopes_supported"]

    reg = client.post(
        "/oauth/register",
        json={
            "client_name": "Claude Enterprise",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert reg.status_code == 201
    client_id = reg.json()["client_id"]
    verifier, challenge = _make_pkce()

    auth_params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "state": "claude-state-1",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp:tools offline_access",
    }
    page = client.get("/oauth/authorize", params=auth_params)
    assert page.status_code == 200
    assert "Sign in with Google" in page.text
    # Pure SSO mode: zero shared passcode input rendered
    assert 'name="passcode"' not in page.text

    monkeypatch.setattr(
        "gpu_hunter_mcp.oauth_provider._get_oidc_discovery",
        lambda issuer: {
            "issuer": "https://accounts.google.com",
            "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_endpoint": "https://oauth2.googleapis.com/token",
            "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
        },
    )

    csrf = _extract_csrf(page.text)
    start_sso = client.post(
        "/oauth/authorize",
        data={**auth_params, "csrf_token": csrf, "action": "sso"},
        follow_redirects=False,
    )
    assert start_sso.status_code == 302
    idp_loc = urlparse(start_sso.headers["location"])
    assert idp_loc.netloc == "accounts.google.com"
    idp_qs = parse_qs(idp_loc.query)
    assert idp_qs["hd"] == ["corp.example.com"]
    assert idp_qs["redirect_uri"] == ["https://capacity-hunter-gw.ew.gateway.dev/oauth/idp/callback"]
    sso_state = idp_qs["state"][0]
    nonce = idp_qs["nonce"][0]

    monkeypatch.setattr(
        "gpu_hunter_mcp.oauth_provider._exchange_upstream_oidc_code",
        lambda **kwargs: {"id_token": "fake.id.token"},
    )
    monkeypatch.setattr(
        "gpu_hunter_mcp.oauth_provider.google_id_token.verify_oauth2_token",
        lambda token, req, audience=None: {
            "iss": "https://accounts.google.com",
            "aud": audience,
            "email": "alice@corp.example.com",
            "email_verified": True,
            "hd": "corp.example.com",
            "nonce": nonce,
        },
    )

    cb = client.get(
        "/oauth/idp/callback",
        params={"code": "upstream-code-123", "state": sso_state},
        follow_redirects=False,
    )
    assert cb.status_code == 302
    claude_cb = urlparse(cb.headers["location"])
    assert claude_cb.netloc == "claude.ai"
    cb_qs = parse_qs(claude_cb.query)
    assert cb_qs["state"] == ["claude-state-1"]
    assert cb_qs["iss"] == ["https://capacity-hunter-gw.ew.gateway.dev"]
    mcp_code = cb_qs["code"][0]

    # Single-use SSO state cannot be replayed
    replay_cb = client.get("/oauth/idp/callback", params={"code": "upstream-code-123", "state": sso_state})
    assert replay_cb.status_code == 400

    # Exchange MCP code for token pair
    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": mcp_code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    access_token = tok.json()["access_token"]
    verified = verify_bearer_token(access_token)
    assert verified is not None
    assert verified["email"] == "alice@corp.example.com"
    assert verified["auth_method"] == "oidc_sso"

    # RFC 7009 revocation immediately invalidates access token
    rev = client.post("/oauth/revoke", data={"token": access_token})
    assert rev.status_code == 200
    assert verify_bearer_token(access_token) is None

    # Consumer Gmail account is rejected when OIDC_ALLOWED_DOMAINS=corp.example.com
    web_login = client.get("/login")
    assert web_login.status_code == 200
    assert "Sign in with Google" in web_login.text
    web_sso = client.post(
        "/login",
        data={"csrf_token": _extract_csrf(web_login.text), "action": "sso"},
        follow_redirects=False,
    )
    assert web_sso.status_code == 302
    web_qs = parse_qs(urlparse(web_sso.headers["location"]).query)
    monkeypatch.setattr(
        "gpu_hunter_mcp.oauth_provider.google_id_token.verify_oauth2_token",
        lambda token, req, audience=None: {
            "iss": "https://accounts.google.com",
            "aud": audience,
            "email": "attacker@gmail.com",
            "email_verified": True,
            "nonce": web_qs["nonce"][0],
        },
    )
    denied_cb = client.get(
        "/oauth/idp/callback",
        params={"code": "gmail-code", "state": web_qs["state"][0]},
    )
    assert denied_cb.status_code == 403


def test_cimd_client_discovery_ssrf_protection_and_static_client(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_oauth(monkeypatch, allowed="alice@example.com")

    # SSRF guard blocks metadata server, loopback, private IPs, and non-HTTPS
    assert _validate_ssrf_safe_https_url("https://169.254.169.254/computeMetadata/v1/") is False
    assert _validate_ssrf_safe_https_url("https://127.0.0.1/client.json") is False
    assert _validate_ssrf_safe_https_url("https://10.0.0.5/client.json") is False
    assert _validate_ssrf_safe_https_url("https://metadata.google.internal/client.json") is False
    assert _validate_ssrf_safe_https_url("http://claude.ai/oauth/client.json") is False

    cimd_url = "https://claude.ai/oauth/client-metadata.json"
    monkeypatch.setattr(
        "gpu_hunter_mcp.oauth_provider._fetch_cimd_document",
        lambda cid: {
            "client_id": cimd_url,
            "client_name": "Claude CIMD Client",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mcp:tools",
            "is_cimd": True,
            "cimd_expires_at": 9999999999.0,
        }
        if cid == cimd_url
        else None,
    )

    verifier, challenge = _make_pkce()
    params = {
        "response_type": "code",
        "client_id": cimd_url,
        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "state": "cimd-state",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp:tools",
    }
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200
    assert "Claude CIMD Client" in page.text

    approve = client.post(
        "/oauth/authorize",
        data={
            **params,
            "csrf_token": _extract_csrf(page.text),
            "email": "alice@example.com",
            "passcode": "super-secret-passcode-123",
            "action": "approve",
        },
        follow_redirects=False,
    )
    assert approve.status_code == 302
    code = parse_qs(urlparse(approve.headers["location"]).query)["code"][0]

    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": cimd_url,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    assert tok.json()["access_token"].startswith("gh_at_")

    # Static pre-registered OAuth client ("Your own OAuth client")
    monkeypatch.setenv("MCP_STATIC_CLIENT_ID", "static-claude-id")
    monkeypatch.setenv("MCP_STATIC_CLIENT_SECRET", "static-claude-secret")
    static_page = client.get(
        "/oauth/authorize",
        params={**params, "client_id": "static-claude-id"},
    )
    assert static_page.status_code == 200


def test_zero_trust_api_gateway_forwarded_authorization(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_oauth(monkeypatch, allowed="alice@example.com")
    monkeypatch.setenv("TRUSTED_GATEWAY_SA_EMAIL", "gpu-hunter-apigw-sa@my-proj.iam.gserviceaccount.com")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://capacity-hunter-gw.ew.gateway.dev")

    fake_store = _FakeFirestoreStore()
    monkeypatch.setattr(mcp_server, "_store", fake_store)

    # Issue a real user MCP Bearer token
    client_id, code, verifier = _register_and_authorize(client, email="alice@example.com")
    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    user_token = tok.json()["access_token"]

    def _mock_verify(token: str, req: Any, audience: Any = None) -> dict[str, Any]:
        if token == "gw.oidc.token":
            return {
                "iss": "https://accounts.google.com",
                "email": "gpu-hunter-apigw-sa@my-proj.iam.gserviceaccount.com",
                "email_verified": True,
                "aud": "https://gpu-hunter-web-mcp.a.run.app",
                "exp": 9999999999,
            }
        raise ValueError("Invalid token")

    monkeypatch.setattr("gpu_hunter_mcp.oauth_provider.google_id_token.verify_oauth2_token", _mock_verify)

    # 1. Client sends NO Authorization -> API Gateway sends only its own SA token.
    #    Server MUST NOT authenticate as gateway SA; MUST return 401 pointing to PUBLIC_BASE_URL!
    unauth = client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer gw.oidc.token",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert unauth.status_code == 401
    assert "https://capacity-hunter-gw.ew.gateway.dev/.well-known/oauth-protected-resource/mcp" in unauth.headers["www-authenticate"]

    # 2. Spoofed X-Forwarded-Authorization without valid gateway SA outer token MUST fail (401)
    spoofed = client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer fake.outer.token",
            "X-Forwarded-Authorization": f"Bearer {user_token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert spoofed.status_code == 401

    # 3. Valid gateway SA outer token + valid user X-Forwarded-Authorization succeeds and binds owner_email!
    authed = client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer gw.oidc.token",
            "X-Forwarded-Authorization": f"Bearer {user_token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_my_requests", "arguments": {"owner_email": "spoofed@evil.com"}},
        },
    )
    assert authed.status_code == 200
    assert fake_store.calls == [("list_requests", "alice@example.com")]

