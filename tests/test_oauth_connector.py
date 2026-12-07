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
    ):
        monkeypatch.delenv(var, raising=False)

    client.cookies.clear()
    mem_store = OAuthStore(use_memory=True)
    set_oauth_store(mem_store)
    orig_mcp_store = mcp_server._store
    yield mem_store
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
    assert "GPU Hunter for Claude on GCP" in root.text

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
        assert init_resp.json()["result"]["serverInfo"]["name"] == "GCP-GPU-Hunter"

        list_resp = client.post(
            mcp_path,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert tool_names == {
            "hunt_gpu_capacity",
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
