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
        "MCP_ADMIN_EMAILS",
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
            "recommend_gpu_architecture",
            "diagnose_capacity_blockers",
            "list_recent_hunts",
            "propose_gpu_provisioning",
            "list_my_requests",
            "approve_gpu_request",
            "decline_gpu_request",
            "delete_gpu_request",
            "start_background_hunt",
            "list_background_hunts",
            "get_background_hunt_details",
            "update_background_hunt",
            "run_background_hunt_now",
            "analyze_mission_with_ai",
            "list_my_alerts",
            "send_test_email_alert",
            "configure_slack_notifications",
            "configure_google_chat_notifications",
            "configure_teams_notifications",
            "get_enterprise_governance_status",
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


def test_access_token_24h_ttl_and_cimd_stale_cache_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from gpu_hunter_mcp import oauth_provider

    assert oauth_provider.ACCESS_TOKEN_TTL_SECONDS == 24 * 3600
    assert oauth_provider.CIMD_CACHE_TTL_SECONDS == 24 * 3600

    store = oauth_provider.OAuthStore(use_memory=True)
    monkeypatch.setattr(oauth_provider, "get_oauth_store", lambda: store)

    cimd_url = "https://claude.ai/oauth/client-metadata.json"
    cache_key = f"cimd_{oauth_provider.hash_secret(cimd_url)}"
    expired_cached = {
        "client_id": cimd_url,
        "client_name": "Claude",
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "mcp:tools",
        "is_cimd": True,
        "cimd_expires_at": 1.0,  # expired
    }
    store.save_client(cache_key, expired_cached)

    # Simulate transient outbound fetch failure when CIMD cache expires
    monkeypatch.setattr(oauth_provider, "_fetch_cimd_document", lambda _cid: None)
    resolved = oauth_provider.resolve_oauth_client(cimd_url)
    assert resolved is not None
    assert resolved["client_id"] == cimd_url


def test_admin_authorized_users_panel_and_immediate_oauth_enforcement(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
) -> None:
    from gpu_hunter_mcp import oauth_provider

    _enable_oauth(monkeypatch, allowed="alice@example.com,carol@example.com")
    monkeypatch.setenv("MCP_SESSION_SECRET", "independent-session-secret-for-test")
    monkeypatch.setattr(
        "gpu_hunter_mcp.web_app.call_mcp_tool",
        lambda *_a, **_kw: _async_val({"requests": [], "hunts": []}),
    )

    # Admin (alice@example.com) logs in to Web Dashboard with deployer passcode
    login_alice = client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "alice@example.com",
            "passcode": "super-secret-passcode-123",
        },
        follow_redirects=False,
    )
    assert login_alice.status_code == 303

    me_alice = client.get("/api/me")
    assert me_alice.status_code == 200
    assert me_alice.json()["email"] == "alice@example.com"
    assert me_alice.json()["is_admin"] is True

    # Admin lists initial authorized users
    listed = client.get("/api/admin/allowed-users")
    assert listed.status_code == 200
    assert listed.json()["passcode_mode"] is True
    assert [u["email"] for u in listed.json()["users"]] == ["alice@example.com", "carol@example.com"]
    assert all(u["has_personal_code"] is False for u in listed.json()["users"])

    # Bob is initially blocked from /login
    bob_login_before = client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "bob@example.com",
            "passcode": "super-secret-passcode-123",
        },
    )
    assert bob_login_before.status_code == 403

    # Alice adds Bob -> gets a unique one-time personal access code (no-store, hashed in store)
    added = client.post("/api/admin/allowed-users", json={"email": "Bob@Example.com"})
    assert added.status_code == 200
    assert added.headers.get("cache-control") == "no-store"
    assert added.json()["added"] == "bob@example.com"
    bob_code = added.json().get("generated_passcode")
    assert isinstance(bob_code, str) and len(bob_code) >= 20
    assert [u["email"] for u in added.json()["users"]] == [
        "alice@example.com",
        "bob@example.com",
        "carol@example.com",
    ]
    bob_entry = [u for u in added.json()["users"] if u["email"] == "bob@example.com"][0]
    assert bob_entry["source"] == "Added in Dashboard"
    assert bob_entry["removable"] is True
    assert bob_entry["has_personal_code"] is True

    # Verify raw passcode is NEVER stored in plaintext in OAuthStore — only a salted PBKDF2 hash
    stored_cfg = oauth_provider.get_oauth_store().get_allowed_users_config()
    bob_hash_rec = stored_cfg["user_passcodes"]["bob@example.com"]
    assert bob_hash_rec["hash"].startswith("pbkdf2_sha256$")
    assert bob_code not in bob_hash_rec["hash"]

    # Admin cannot remove herself (deployer/admin protection)
    self_rm = client.post("/api/admin/allowed-users/remove", json={"email": "alice@example.com"})
    assert self_rm.status_code == 400
    assert "deployer/admin" in self_rm.json()["detail"]

    # Domain restriction enforcement when OIDC_ALLOWED_DOMAINS is set
    monkeypatch.setenv("OIDC_ALLOWED_DOMAINS", "example.com")
    bad_dom = client.post("/api/admin/allowed-users", json={"email": "intruder@evil.com"})
    assert bad_dom.status_code == 400
    assert "OIDC_ALLOWED_DOMAINS" in bad_dom.json()["detail"]
    monkeypatch.delenv("OIDC_ALLOWED_DOMAINS", raising=False)

    # Admin issues a personal code for deploy-time user carol@example.com
    rot_carol = client.post("/api/admin/allowed-users/rotate-code", json={"email": "carol@example.com"})
    assert rot_carol.status_code == 200
    assert rot_carol.headers.get("cache-control") == "no-store"
    carol_code_1 = rot_carol.json()["generated_passcode"]
    assert isinstance(carol_code_1, str) and len(carol_code_1) >= 20 and carol_code_1 != bob_code
    carol_entry = [u for u in rot_carol.json()["users"] if u["email"] == "carol@example.com"][0]
    assert carol_entry["has_personal_code"] is True

    # Rotating for an unknown user returns 404
    rot_missing = client.post("/api/admin/allowed-users/rotate-code", json={"email": "nobody@example.com"})
    assert rot_missing.status_code == 404

    # Anti-impersonation: Carol's old shared deploy passcode is NOW rejected (401)
    client.cookies.clear()
    carol_shared = client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "carol@example.com",
            "passcode": "super-secret-passcode-123",
        },
        follow_redirects=False,
    )
    assert carol_shared.status_code == 401

    # Anti-impersonation: Carol cannot impersonate Bob using Carol's code (401)
    carol_as_bob = client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "bob@example.com",
            "passcode": carol_code_1,
        },
        follow_redirects=False,
    )
    assert carol_as_bob.status_code == 401

    # Carol's personal code works on /login
    carol_ok = client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "carol@example.com",
            "passcode": carol_code_1,
        },
        follow_redirects=False,
    )
    assert carol_ok.status_code == 303

    # Alice rotates Carol's code again -> carol_code_1 is invalidated immediately
    client.cookies.clear()
    client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "alice@example.com",
            "passcode": "super-secret-passcode-123",
        },
        follow_redirects=False,
    )
    rot_carol_2 = client.post("/api/admin/allowed-users/rotate-code", json={"email": "carol@example.com"})
    assert rot_carol_2.status_code == 200
    carol_code_2 = rot_carol_2.json()["generated_passcode"]
    assert carol_code_2 != carol_code_1

    client.cookies.clear()
    assert client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "carol@example.com",
            "passcode": carol_code_1,
        },
        follow_redirects=False,
    ).status_code == 401
    assert client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "carol@example.com",
            "passcode": carol_code_2,
        },
        follow_redirects=False,
    ).status_code == 303

    # Alice removes deploy-time non-admin user carol@example.com -> deletes her hash too
    client.cookies.clear()
    client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "alice@example.com",
            "passcode": "super-secret-passcode-123",
        },
        follow_redirects=False,
    )
    rm_carol = client.post("/api/admin/allowed-users/remove", json={"email": "carol@example.com"})
    assert rm_carol.status_code == 200
    assert [u["email"] for u in rm_carol.json()["users"]] == ["alice@example.com", "bob@example.com"]
    assert "carol@example.com" not in oauth_provider.get_allowed_emails()
    assert "carol@example.com" not in oauth_provider.get_oauth_store().get_allowed_users_config()["user_passcodes"]

    # Anti-impersonation for Bob: shared deploy passcode fails (401), Bob trying Alice's email with Bob's code fails (401)
    client.cookies.clear()
    assert client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "bob@example.com",
            "passcode": "super-secret-passcode-123",
        },
        follow_redirects=False,
    ).status_code == 401
    assert client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "alice@example.com",
            "passcode": bob_code,
        },
        follow_redirects=False,
    ).status_code == 401

    # Bob logs in to /login with his personal code -> succeeds!
    login_bob = client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "bob@example.com",
            "passcode": bob_code,
        },
        follow_redirects=False,
    )
    assert login_bob.status_code == 303

    me_bob = client.get("/api/me")
    assert me_bob.status_code == 200
    assert me_bob.json()["email"] == "bob@example.com"
    assert me_bob.json()["is_admin"] is False

    # Bob CANNOT access admin allowed-users endpoints (403)
    assert client.get("/api/admin/allowed-users").status_code == 403
    assert client.post("/api/admin/allowed-users", json={"email": "eve@example.com"}).status_code == 403
    assert client.post("/api/admin/allowed-users/rotate-code", json={"email": "alice@example.com"}).status_code == 403
    assert client.post("/api/admin/allowed-users/remove", json={"email": "alice@example.com"}).status_code == 403

    # Bob completes full OAuth authorize + token exchange with his personal code
    bob_client_id, bob_auth_code, bob_verifier = _register_and_authorize(
        client,
        email="bob@example.com",
        passcode=bob_code,
    )
    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": bob_auth_code,
            "client_id": bob_client_id,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "code_verifier": bob_verifier,
        },
    )
    assert tok.status_code == 200
    token_info = verify_bearer_token(tok.json()["access_token"])
    assert token_info is not None
    assert token_info["email"] == "bob@example.com"

    # Alice logs back in, removes Bob -> Bob's hash & access are revoked
    client.cookies.clear()
    client.post(
        "/login",
        data={
            "csrf_token": oauth_provider.create_csrf_token(),
            "email": "alice@example.com",
            "passcode": "super-secret-passcode-123",
        },
        follow_redirects=False,
    )
    rm_bob = client.post("/api/admin/allowed-users/remove", json={"email": "bob@example.com"})
    assert rm_bob.status_code == 200
    assert oauth_provider.is_email_allowed("bob@example.com") is False
    assert "bob@example.com" not in oauth_provider.get_oauth_store().get_allowed_users_config()["user_passcodes"]

    # SSO-only mode (no MCP_OAUTH_PASSCODE): adding a user omits generated_passcode, rotate-code returns 400
    monkeypatch.setenv("MCP_OAUTH_PASSCODE", "")
    sso_add = client.post("/api/admin/allowed-users", json={"email": "dave@example.com"})
    assert sso_add.status_code == 200
    assert sso_add.json()["passcode_mode"] is False
    assert "generated_passcode" not in sso_add.json()
    sso_rot = client.post("/api/admin/allowed-users/rotate-code", json={"email": "dave@example.com"})
    assert sso_rot.status_code == 400
    assert "Corporate SSO" in sso_rot.json()["detail"]

    # Dashboard HTML contains the admin panel & passcode banner elements
    ui = client.get("/")
    assert ui.status_code == 200
    assert 'id="admin-users-card"' in ui.text
    assert 'id="admin-new-email"' in ui.text
    assert 'id="admin-passcode-banner"' in ui.text
    assert "rotateUserCode" in ui.text


async def _async_val(val: Any) -> Any:
    return val


def test_oauth_store_firestore_authorized_users_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    from gpu_hunter_mcp import oauth_provider
    from gpu_hunter_mcp.oauth_provider import OAuthStore, hash_user_passcode, verify_passcode_hash

    monkeypatch.setattr(oauth_provider.firestore, "transactional", lambda fn: fn)

    docs: dict[str, dict[str, dict[str, Any]]] = {}

    class _Snap:
        def __init__(self, data: dict[str, Any] | None) -> None:
            self._data = dict(data) if data is not None else None
            self.exists = data is not None

        def to_dict(self) -> dict[str, Any]:
            return dict(self._data or {})

    class _DocRef:
        def __init__(self, col: str, doc_id: str) -> None:
            self._col = docs.setdefault(col, {})
            self._id = doc_id

        def get(self, transaction: Any = None) -> _Snap:  # noqa: ARG002
            return _Snap(self._col.get(self._id))

        def set(self, data: dict[str, Any]) -> None:
            self._col[self._id] = dict(data)

    class _Col:
        def __init__(self, name: str) -> None:
            self._name = name

        def document(self, doc_id: str) -> _DocRef:
            return _DocRef(self._name, doc_id)

    class _Tx:
        def set(self, ref: _DocRef, data: dict[str, Any]) -> None:
            ref.set(data)

    class _Client:
        def collection(self, name: str) -> _Col:
            return _Col(name)

        def transaction(self) -> _Tx:
            return _Tx()

    store = OAuthStore(project_id="proj-fs", database="gcp-capacity-hunter", client=_Client())
    assert store.get_allowed_users_config() == {
        "added_emails": [],
        "revoked_emails": [],
        "user_passcodes": {},
        "user_roles": {},
    }

    bob_hash = hash_user_passcode("bob-personal-secret-1")
    after_add = store.add_allowed_email(
        "Bob@Company.com",
        actor_email="Alice@Company.com",
        passcode_hash=bob_hash,
    )
    assert after_add["added_emails"] == ["bob@company.com"]
    assert after_add["updated_by"] == "alice@company.com"
    assert verify_passcode_hash("bob-personal-secret-1", after_add["user_passcodes"]["bob@company.com"]["hash"])
    assert not verify_passcode_hash("wrong-secret", after_add["user_passcodes"]["bob@company.com"]["hash"])

    bob_hash_2 = hash_user_passcode("bob-personal-secret-2")
    after_rot = store.set_user_passcode_hash("bob@company.com", bob_hash_2, actor_email="alice@company.com")
    assert verify_passcode_hash("bob-personal-secret-2", after_rot["user_passcodes"]["bob@company.com"]["hash"])
    assert not verify_passcode_hash("bob-personal-secret-1", after_rot["user_passcodes"]["bob@company.com"]["hash"])

    after_rm = store.remove_allowed_email("carol@company.com", actor_email="alice@company.com", in_env=True)
    assert after_rm["added_emails"] == ["bob@company.com"]
    assert after_rm["revoked_emails"] == ["carol@company.com"]
    assert "bob@company.com" in after_rm["user_passcodes"]

    after_rm_bob = store.remove_allowed_email("bob@company.com", actor_email="alice@company.com", in_env=False)
    assert after_rm_bob["added_emails"] == []
    assert "bob@company.com" not in after_rm_bob["user_passcodes"]

    reloaded = store.get_allowed_users_config()
    assert reloaded["added_emails"] == []
    assert reloaded["revoked_emails"] == ["carol@company.com"]
    assert reloaded["user_passcodes"] == {}




