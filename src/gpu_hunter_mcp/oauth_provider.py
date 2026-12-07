import base64
from datetime import datetime, timezone
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from google.auth.transport import requests as google_requests
from google.cloud import firestore
from google.oauth2 import id_token as google_id_token

SESSION_COOKIE_NAME = "gpu_hunter_session"
ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 300
CSRF_TTL_SECONDS = 900
SESSION_TTL_SECONDS = 24 * 3600

_INTERNAL_BRIDGE_SECRET = secrets.token_urlsafe(32)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_oauth_store: "OAuthStore | None" = None


def is_oauth_mode() -> bool:
    return os.getenv("MCP_AUTH_MODE", "iam").strip().lower() == "oauth"


def get_oauth_passcode() -> str:
    return os.getenv("MCP_OAUTH_PASSCODE", "").strip()


def get_allowed_emails() -> set[str]:
    raw = os.getenv("MCP_ALLOWED_EMAILS", "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def get_internal_bridge_secret() -> str:
    return _INTERNAL_BRIDGE_SECRET


def _get_signing_key() -> bytes:
    secret = os.getenv("MCP_SESSION_SECRET", "").strip() or get_oauth_passcode()
    if not secret:
        return b""
    return hashlib.sha256(f"gpu-hunter-signing:{secret}".encode("utf-8")).digest()


def get_external_base_url(request_or_scope: Any) -> str:
    configured = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured

    if isinstance(request_or_scope, dict):
        raw_headers = request_or_scope.get("headers") or []
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
        scheme = request_or_scope.get("scheme", "http")
        server = request_or_scope.get("server")
        default_host = f"{server[0]}:{server[1]}" if server and len(server) >= 2 else "127.0.0.1"
    else:
        headers = {k.lower(): v for k, v in request_or_scope.headers.items()}
        scheme = request_or_scope.url.scheme
        default_host = request_or_scope.url.netloc or "127.0.0.1"

    fwd_proto = headers.get("x-forwarded-proto", "").split(",")[0].strip()
    fwd_host = headers.get("x-forwarded-host", "").split(",")[0].strip()
    host = fwd_host or headers.get("host", "").strip() or default_host
    proto = fwd_proto or scheme or "http"
    return f"{proto}://{host}".rstrip("/")


def hash_secret(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    if not code_verifier or not code_challenge:
        return False
    if not (43 <= len(code_verifier) <= 128):
        return False
    try:
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    except UnicodeEncodeError:
        return False
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, code_challenge)


def validate_redirect_uri(uri: str) -> bool:
    if not uri:
        return False
    try:
        parsed = urlparse(uri)
    except Exception:
        return False
    if parsed.fragment:
        return False
    if not parsed.hostname:
        return False
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return True
    if scheme == "http" and parsed.hostname.lower() in ("localhost", "127.0.0.1", "::1"):
        return True
    return False


def is_valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match((email or "").strip()))


def is_email_allowed(email: str) -> bool:
    normalized = (email or "").strip().lower()
    if not is_valid_email(normalized):
        return False
    allowed = get_allowed_emails()
    if not allowed:
        return True
    return normalized in allowed


def _sign_payload(payload_dict: dict[str, Any]) -> str:
    key = _get_signing_key()
    if not key:
        raise RuntimeError("Signing key is unavailable because MCP_OAUTH_PASSCODE is not configured.")
    raw = json.dumps(payload_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    sig = hmac.new(key, b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_signed_payload(token: str) -> dict[str, Any] | None:
    key = _get_signing_key()
    if not key or not token or "." not in token:
        return None
    try:
        b64, sig = token.rsplit(".", 1)
        expected_sig = hmac.new(key, b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if float(data.get("exp", 0)) < time.time():
            return None
        return data
    except Exception:
        return None


def create_csrf_token() -> str:
    return _sign_payload({
        "kind": "csrf",
        "nonce": secrets.token_urlsafe(12),
        "exp": int(time.time()) + CSRF_TTL_SECONDS,
    })


def verify_csrf_token(token: str) -> bool:
    data = _verify_signed_payload(token)
    return bool(data and data.get("kind") == "csrf")


def create_session_cookie_value(email: str) -> str:
    return _sign_payload({
        "kind": "session",
        "email": email.strip().lower(),
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    })


def verify_session_cookie_value(value: str) -> str | None:
    data = _verify_signed_payload(value)
    if not data or data.get("kind") != "session":
        return None
    email = str(data.get("email", "")).strip().lower()
    if not is_email_allowed(email):
        return None
    return email


class OAuthStore:
    """Firestore-backed (with in-memory test fallback) storage for OAuth 2.1 clients, codes, and tokens."""

    def __init__(
        self,
        project_id: str | None = None,
        database: str | None = None,
        client: Any | None = None,
        use_memory: bool = False,
    ) -> None:
        self.use_memory = use_memory
        if use_memory:
            self.client = None
            self._clients: dict[str, dict[str, Any]] = {}
            self._codes: dict[str, dict[str, Any]] = {}
            self._tokens: dict[str, dict[str, Any]] = {}
        else:
            resolved = project_id or os.getenv("FIRESTORE_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")
            db_name = database or os.getenv("FIRESTORE_DATABASE", "gpu-hunter")
            self.client = client or firestore.Client(project=resolved, database=db_name)

    def save_client(self, client_id: str, data: dict[str, Any]) -> None:
        if self.use_memory:
            self._clients[client_id] = dict(data)
            return
        self.client.collection("oauth_clients").document(client_id).set(data)

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        if self.use_memory:
            item = self._clients.get(client_id)
            return dict(item) if item else None
        snap = self.client.collection("oauth_clients").document(client_id).get()
        return snap.to_dict() if snap.exists else None

    def save_auth_code(self, code_hash: str, data: dict[str, Any]) -> None:
        if self.use_memory:
            self._codes[code_hash] = dict(data)
            return
        self.client.collection("oauth_codes").document(code_hash).set(data)

    def consume_auth_code(self, code_hash: str) -> dict[str, Any] | None:
        if self.use_memory:
            item = self._codes.pop(code_hash, None)
            return dict(item) if item else None

        ref = self.client.collection("oauth_codes").document(code_hash)
        transaction = self.client.transaction()

        @firestore.transactional
        def _txn(tx: Any) -> dict[str, Any] | None:
            snap = ref.get(transaction=tx)
            if not snap.exists:
                return None
            data = snap.to_dict()
            tx.delete(ref)
            return data

        return _txn(transaction)

    def save_token(self, token_hash: str, data: dict[str, Any]) -> None:
        if self.use_memory:
            self._tokens[token_hash] = dict(data)
            return
        self.client.collection("oauth_tokens").document(token_hash).set(data)

    def get_token(self, token_hash: str) -> dict[str, Any] | None:
        if self.use_memory:
            item = self._tokens.get(token_hash)
            return dict(item) if item else None
        snap = self.client.collection("oauth_tokens").document(token_hash).get()
        return snap.to_dict() if snap.exists else None

    def delete_token(self, token_hash: str) -> None:
        if self.use_memory:
            self._tokens.pop(token_hash, None)
            return
        self.client.collection("oauth_tokens").document(token_hash).delete()


def get_oauth_store() -> OAuthStore:
    global _oauth_store
    if _oauth_store is None:
        _oauth_store = OAuthStore()
    return _oauth_store


def set_oauth_store(store: OAuthStore | None) -> None:
    global _oauth_store
    _oauth_store = store


def verify_bearer_token(token: str) -> dict[str, Any] | None:
    if not token:
        return None

    token_record = get_oauth_store().get_token(hash_secret(token))
    if token_record:
        if token_record.get("token_type") != "access":
            return None
        if float(token_record.get("expires_at", 0)) <= time.time():
            return None
        email = str(token_record.get("owner_email", "")).strip().lower()
        if not is_email_allowed(email):
            return None
        return {
            "email": email,
            "auth_method": "oauth",
            "scope": token_record.get("scope", "mcp:tools"),
            "client_id": token_record.get("client_id", ""),
        }

    # Secondary check for local Claude Desktop / Claude Code bridge using gcloud OIDC ID tokens
    if token.count(".") == 2:
        try:
            payload = google_id_token.verify_oauth2_token(token, google_requests.Request())
            if payload.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
                return None
            if not payload.get("email_verified"):
                return None
            email = str(payload.get("email", "")).strip().lower()
            if not is_email_allowed(email):
                return None
            return {
                "email": email,
                "auth_method": "google_oidc",
                "scope": "mcp:tools",
                "client_id": str(payload.get("aud", "")),
            }
        except Exception:
            return None

    return None


def _oauth_error(error: str, description: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": error, "error_description": description},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _append_query_params(uri: str, params: dict[str, str]) -> str:
    parsed = urlparse(uri)
    existing = parse_qs(parsed.query, keep_blank_values=True)
    merged: list[tuple[str, str]] = []
    for k, vals in existing.items():
        if k not in params:
            for v in vals:
                merged.append((k, v))
    for k, v in params.items():
        if v is not None:
            merged.append((k, v))
    new_query = urlencode(merged)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))


async def _parse_form_or_json(request: Request) -> dict[str, str]:
    raw_bytes = await request.body()
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            parsed = json.loads(raw_bytes.decode("utf-8") or "{}")
            return {str(k): "" if v is None else str(v) for k, v in parsed.items()}
        except Exception:
            return {}
    parsed_qs = parse_qs(raw_bytes.decode("utf-8"), keep_blank_values=True)
    return {k: vals[0] if vals else "" for k, vals in parsed_qs.items()}


def _extract_basic_client_creds(request: Request) -> tuple[str | None, str | None]:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return None, None
    try:
        decoded = base64.b64decode(auth.split(" ", 1)[1].strip()).decode("utf-8")
        if ":" not in decoded:
            return None, None
        cid, csecret = decoded.split(":", 1)
        return cid, csecret
    except Exception:
        return None, None


def _authenticate_client(
    client_id: str,
    client_secret: str | None,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    if not client_id:
        return None, _oauth_error("invalid_client", "Missing client_id.", status_code=401)
    client = get_oauth_store().get_client(client_id)
    if not client:
        return None, _oauth_error("invalid_client", "Unknown client_id.", status_code=401)
    auth_method = client.get("token_endpoint_auth_method", "none")
    if auth_method != "none":
        expected_hash = client.get("client_secret_hash", "")
        if not client_secret or not expected_hash or not hmac.compare_digest(hash_secret(client_secret), expected_hash):
            return None, _oauth_error("invalid_client", "Invalid client credentials.", status_code=401)
    return client, None


def _render_auth_page(
    *,
    title: str,
    subtitle: str,
    action_url: str,
    csrf_token: str,
    submit_label: str,
    error_message: str = "",
    email_prefill: str = "",
    hidden_fields: dict[str, str] | None = None,
    show_deny_button: bool = False,
    client_badge: str = "",
) -> str:
    hidden_html = "\n".join(
        f'<input type="hidden" name="{html.escape(k, quote=True)}" value="{html.escape(v, quote=True)}" />'
        for k, v in (hidden_fields or {}).items()
    )
    error_html = (
        f'<div class="err">{html.escape(error_message)}</div>'
        if error_message
        else ""
    )
    badge_html = (
        f'<div class="badge">{html.escape(client_badge)}</div>'
        if client_badge
        else ""
    )
    deny_html = (
        '<button type="submit" name="action" value="deny" class="btn-secondary" formnovalidate>Cancel</button>'
        if show_deny_button
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} — GCP Capacity Hunter</title>
  <style>
    :root {{
      --bg: #0b0f19;
      --card: #121826;
      --border: #263147;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-hover: #0ea5e9;
      --danger-bg: rgba(239, 68, 68, 0.14);
      --danger-border: rgba(239, 68, 68, 0.45);
      --danger-text: #fca5a5;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: radial-gradient(circle at top, #172033 0%, var(--bg) 60%);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      padding: 20px;
    }}
    .card {{
      width: 100%;
      max-width: 440px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 28px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
    }}
    h1 {{ margin: 0 0 6px; font-size: 1.35rem; font-weight: 650; }}
    .sub {{ margin: 0 0 18px; color: var(--muted); font-size: 0.92rem; line-height: 1.45; }}
    .badge {{
      background: rgba(56, 189, 248, 0.1);
      border: 1px solid rgba(56, 189, 248, 0.35);
      color: #7dd3fc;
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 0.85rem;
      margin-bottom: 18px;
      word-break: break-word;
    }}
    .err {{
      background: var(--danger-bg);
      border: 1px solid var(--danger-border);
      color: var(--danger-text);
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 0.88rem;
      margin-bottom: 16px;
    }}
    label {{ display: block; font-size: 0.85rem; color: var(--muted); margin-bottom: 6px; font-weight: 500; }}
    input[type="email"], input[type="password"], input[type="text"] {{
      width: 100%;
      padding: 10px 12px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: #0b101b;
      color: var(--text);
      font-size: 0.95rem;
      margin-bottom: 14px;
    }}
    input:focus {{ outline: 2px solid var(--accent); border-color: transparent; }}
    .actions {{ display: flex; gap: 10px; margin-top: 6px; }}
    button {{
      flex: 1;
      padding: 11px 14px;
      border-radius: 8px;
      border: none;
      font-size: 0.95rem;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-primary {{ background: var(--accent); color: #062133; }}
    .btn-primary:hover {{ background: var(--accent-hover); }}
    .btn-secondary {{ background: transparent; border: 1px solid var(--border); color: var(--muted); flex: 0 0 auto; }}
    .btn-secondary:hover {{ color: var(--text); border-color: #475569; }}
    .foot {{ margin-top: 16px; font-size: 0.78rem; color: var(--muted); line-height: 1.4; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    <p class="sub">{html.escape(subtitle)}</p>
    {badge_html}
    {error_html}
    <form method="POST" action="{html.escape(action_url, quote=True)}">
      <input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}" />
      {hidden_html}
      <label for="email">Authorized User Email</label>
      <input id="email" name="email" type="email" required autocomplete="email"
             placeholder="you@company.com" value="{html.escape(email_prefill, quote=True)}" />
      <label for="passcode">Connector Access Code</label>
      <input id="passcode" name="passcode" type="password" required
             placeholder="Enter passcode from deploy.sh" />
      <div class="actions">
        <button type="submit" name="action" value="approve" class="btn-primary">{html.escape(submit_label)}</button>
        {deny_html}
      </div>
    </form>
    <p class="foot">100% customer-hosted on Google Cloud Run. Proposals remain gated behind explicit human approval ($0 spend until accepted).</p>
  </div>
</body>
</html>"""


def _render_error_page(title: str, message: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} — GCP Capacity Hunter</title>
  <style>
    body {{
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      background: #0b0f19; color: #e2e8f0; font-family: system-ui, sans-serif; padding: 20px;
    }}
    .card {{
      max-width: 460px; background: #121826; border: 1px solid #263147;
      border-radius: 14px; padding: 26px;
    }}
    h1 {{ margin: 0 0 10px; font-size: 1.25rem; color: #fca5a5; }}
    p {{ margin: 0; color: #cbd5e1; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(message)}</p>
  </div>
</body>
</html>"""


def create_oauth_router() -> APIRouter:
    router = APIRouter()

    @router.get("/.well-known/oauth-protected-resource")
    @router.get("/.well-known/oauth-protected-resource/mcp")
    @router.get("/.well-known/oauth-protected-resource/mcp/")
    async def protected_resource_metadata(request: Request) -> JSONResponse:
        base = get_external_base_url(request)
        path = request.url.path
        resource = f"{base}/mcp/" if path.endswith("/mcp/") else f"{base}/mcp"
        return JSONResponse({
            "resource": resource,
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp:tools"],
        })

    @router.get("/.well-known/oauth-authorization-server")
    @router.get("/.well-known/openid-configuration")
    async def authorization_server_metadata(request: Request) -> JSONResponse:
        base = get_external_base_url(request)
        return JSONResponse({
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["mcp:tools"],
        })

    @router.post("/oauth/register")
    async def register_client(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return _oauth_error("invalid_client_metadata", "Request body must be valid JSON.")

        redirect_uris = body.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return _oauth_error("invalid_redirect_uri", "redirect_uris must be a non-empty list.")
        if not all(isinstance(u, str) and validate_redirect_uri(u) for u in redirect_uris):
            return _oauth_error(
                "invalid_redirect_uri",
                "Each redirect_uri must use HTTPS (or http://localhost / 127.0.0.1) without a fragment.",
            )

        auth_method = str(body.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            return _oauth_error("invalid_client_metadata", f"Unsupported token_endpoint_auth_method '{auth_method}'.")

        client_id = f"mcp_{secrets.token_urlsafe(18)}"
        client_name = str(body.get("client_name") or "MCP Client")[:120]
        issued_at = int(time.time())

        record: dict[str, Any] = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": auth_method,
            "grant_types": body.get("grant_types") or ["authorization_code", "refresh_token"],
            "response_types": body.get("response_types") or ["code"],
            "scope": str(body.get("scope") or "mcp:tools"),
            "client_id_issued_at": issued_at,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        response_payload: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": issued_at,
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "grant_types": record["grant_types"],
            "response_types": record["response_types"],
            "token_endpoint_auth_method": auth_method,
            "scope": record["scope"],
        }

        if auth_method != "none":
            raw_secret = f"mcps_{secrets.token_urlsafe(24)}"
            record["client_secret_hash"] = hash_secret(raw_secret)
            response_payload["client_secret"] = raw_secret
            response_payload["client_secret_expires_at"] = 0

        get_oauth_store().save_client(client_id, record)
        return JSONResponse(status_code=201, content=response_payload)

    def _validate_authorize_params(params: dict[str, str]) -> tuple[dict[str, Any] | None, str | None, bool]:
        client_id = params.get("client_id", "").strip()
        redirect_uri = params.get("redirect_uri", "").strip()
        response_type = params.get("response_type", "").strip()
        code_challenge = params.get("code_challenge", "").strip()
        code_challenge_method = params.get("code_challenge_method", "").strip()

        client = get_oauth_store().get_client(client_id) if client_id else None
        if not client:
            return None, "Unknown or missing client_id.", False
        if not redirect_uri or redirect_uri not in client.get("redirect_uris", []):
            return None, "redirect_uri is missing or does not match registered redirect_uris.", False
        if response_type != "code":
            return client, "response_type must be 'code'.", True
        if not code_challenge or code_challenge_method != "S256":
            return client, "PKCE S256 (code_challenge and code_challenge_method=S256) is required.", True
        return client, None, True

    @router.get("/oauth/authorize", response_class=HTMLResponse)
    async def authorize_get(request: Request) -> HTMLResponse:
        params = dict(request.query_params)
        client, err, safe_redirect = _validate_authorize_params(params)
        if err:
            if safe_redirect and client:
                target = _append_query_params(
                    params["redirect_uri"],
                    {
                        "error": "invalid_request",
                        "error_description": err,
                        **({"state": params["state"]} if params.get("state") else {}),
                    },
                )
                return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]
            return HTMLResponse(content=_render_error_page("Authorization Error", err), status_code=400)

        if not get_oauth_passcode():
            return HTMLResponse(
                content=_render_error_page(
                    "Connector Not Configured",
                    "MCP_OAUTH_PASSCODE is not configured on the server.",
                ),
                status_code=503,
            )

        hidden_keys = (
            "client_id",
            "redirect_uri",
            "response_type",
            "state",
            "code_challenge",
            "code_challenge_method",
            "scope",
            "resource",
        )
        hidden = {k: params[k] for k in hidden_keys if params.get(k)}
        redirect_host = urlparse(params["redirect_uri"]).netloc
        client_name = (client or {}).get("client_name") or params["client_id"]
        scope = params.get("scope") or "mcp:tools"
        default_email = os.getenv("DEFAULT_USER_EMAIL", "")

        page = _render_auth_page(
            title="Connect Claude to GCP Capacity Hunter",
            subtitle="Sign in with your authorized email and Connector Access Code to grant MCP tool access.",
            action_url="/oauth/authorize",
            csrf_token=create_csrf_token(),
            submit_label="Approve & Connect",
            email_prefill=default_email,
            hidden_fields=hidden,
            show_deny_button=True,
            client_badge=f"App: {client_name} • Redirect: {redirect_host} • Scope: {scope}",
        )
        return HTMLResponse(content=page, status_code=200)

    @router.post("/oauth/authorize", response_class=HTMLResponse)
    async def authorize_post(request: Request) -> HTMLResponse:
        form = await _parse_form_or_json(request)
        params = {**dict(request.query_params), **form}
        client, err, safe_redirect = _validate_authorize_params(params)
        if err:
            if safe_redirect and client:
                target = _append_query_params(
                    params["redirect_uri"],
                    {
                        "error": "invalid_request",
                        "error_description": err,
                        **({"state": params["state"]} if params.get("state") else {}),
                    },
                )
                return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]
            return HTMLResponse(content=_render_error_page("Authorization Error", err), status_code=400)

        expected_passcode = get_oauth_passcode()
        if not expected_passcode:
            return HTMLResponse(
                content=_render_error_page(
                    "Connector Not Configured",
                    "MCP_OAUTH_PASSCODE is not configured on the server.",
                ),
                status_code=503,
            )

        redirect_uri = params["redirect_uri"]
        state = params.get("state", "")
        if params.get("action") == "deny":
            if not verify_csrf_token(params.get("csrf_token", "")):
                return HTMLResponse(content=_render_error_page("Invalid Session", "CSRF check failed."), status_code=400)
            target = _append_query_params(
                redirect_uri,
                {
                    "error": "access_denied",
                    "error_description": "User declined authorization.",
                    **({"state": state} if state else {}),
                },
            )
            return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]

        hidden_keys = (
            "client_id",
            "redirect_uri",
            "response_type",
            "state",
            "code_challenge",
            "code_challenge_method",
            "scope",
            "resource",
        )
        hidden = {k: params[k] for k in hidden_keys if params.get(k)}
        redirect_host = urlparse(redirect_uri).netloc
        client_name = (client or {}).get("client_name") or params["client_id"]
        scope = params.get("scope") or "mcp:tools"
        email = params.get("email", "").strip().lower()
        passcode = params.get("passcode", "").strip()
        badge = f"App: {client_name} • Redirect: {redirect_host} • Scope: {scope}"

        def _rerender(msg: str, status_code: int) -> HTMLResponse:
            return HTMLResponse(
                content=_render_auth_page(
                    title="Connect Claude to GCP Capacity Hunter",
                    subtitle="Sign in with your authorized email and Connector Access Code to grant MCP tool access.",
                    action_url="/oauth/authorize",
                    csrf_token=create_csrf_token(),
                    submit_label="Approve & Connect",
                    error_message=msg,
                    email_prefill=email,
                    hidden_fields=hidden,
                    show_deny_button=True,
                    client_badge=badge,
                ),
                status_code=status_code,
            )

        if not verify_csrf_token(params.get("csrf_token", "")):
            return _rerender("Session expired or invalid CSRF token. Please try again.", 400)
        if not is_valid_email(email):
            return _rerender("Please enter a valid email address.", 400)
        if not is_email_allowed(email):
            return _rerender(f"Email '{email}' is not in MCP_ALLOWED_EMAILS for this project.", 403)
        if not hmac.compare_digest(passcode, expected_passcode):
            return _rerender("Invalid Connector Access Code.", 401)

        raw_code = secrets.token_urlsafe(32)
        get_oauth_store().save_auth_code(
            hash_secret(raw_code),
            {
                "client_id": params["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": params["code_challenge"],
                "code_challenge_method": "S256",
                "owner_email": email,
                "scope": scope,
                "resource": params.get("resource", ""),
                "expires_at": time.time() + AUTH_CODE_TTL_SECONDS,
            },
        )
        target = _append_query_params(
            redirect_uri,
            {
                "code": raw_code,
                **({"state": state} if state else {}),
            },
        )
        return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]

    @router.post("/oauth/token")
    async def token_endpoint(request: Request) -> JSONResponse:
        form = await _parse_form_or_json(request)
        basic_id, basic_secret = _extract_basic_client_creds(request)
        grant_type = form.get("grant_type", "").strip()
        client_id = (basic_id or form.get("client_id", "")).strip()
        client_secret = basic_secret if basic_id is not None else form.get("client_secret")

        if grant_type == "authorization_code":
            _, err_resp = _authenticate_client(client_id, client_secret)
            if err_resp:
                return err_resp

            raw_code = form.get("code", "").strip()
            redirect_uri = form.get("redirect_uri", "").strip()
            code_verifier = form.get("code_verifier", "").strip()
            if not raw_code or not redirect_uri or not code_verifier:
                return _oauth_error("invalid_request", "Missing code, redirect_uri, or code_verifier.")

            code_data = get_oauth_store().consume_auth_code(hash_secret(raw_code))
            if not code_data:
                return _oauth_error("invalid_grant", "Authorization code is invalid or has already been used.")
            if float(code_data.get("expires_at", 0)) <= time.time():
                return _oauth_error("invalid_grant", "Authorization code has expired.")
            if code_data.get("client_id") != client_id:
                return _oauth_error("invalid_grant", "client_id does not match authorization code.")
            if code_data.get("redirect_uri") != redirect_uri:
                return _oauth_error("invalid_grant", "redirect_uri does not match authorization code.")
            if not verify_pkce_s256(code_verifier, str(code_data.get("code_challenge", ""))):
                return _oauth_error("invalid_grant", "PKCE code_verifier verification failed.")

            owner_email = str(code_data["owner_email"]).lower()
            scope = str(code_data.get("scope") or "mcp:tools")
            return _issue_token_pair(client_id=client_id, owner_email=owner_email, scope=scope)

        if grant_type == "refresh_token":
            raw_refresh = form.get("refresh_token", "").strip()
            if not raw_refresh:
                return _oauth_error("invalid_request", "Missing refresh_token.")

            store = get_oauth_store()
            rt_hash = hash_secret(raw_refresh)
            rt_data = store.get_token(rt_hash)
            if not rt_data or rt_data.get("token_type") != "refresh":
                return _oauth_error("invalid_grant", "Invalid refresh_token.")
            if float(rt_data.get("expires_at", 0)) <= time.time():
                store.delete_token(rt_hash)
                return _oauth_error("invalid_grant", "Refresh token has expired.")

            effective_client_id = client_id or str(rt_data.get("client_id", ""))
            if rt_data.get("client_id") != effective_client_id:
                return _oauth_error("invalid_grant", "client_id does not match refresh_token.")
            _, err_resp = _authenticate_client(effective_client_id, client_secret)
            if err_resp:
                return err_resp

            owner_email = str(rt_data.get("owner_email", "")).lower()
            if not is_email_allowed(owner_email):
                return _oauth_error("invalid_grant", "User email is no longer authorized.")

            # Rotate refresh token (single-use)
            store.delete_token(rt_hash)
            scope = str(rt_data.get("scope") or "mcp:tools")
            return _issue_token_pair(client_id=effective_client_id, owner_email=owner_email, scope=scope)

        return _oauth_error("unsupported_grant_type", f"Unsupported grant_type '{grant_type}'.")

    def _issue_token_pair(client_id: str, owner_email: str, scope: str) -> JSONResponse:
        now = time.time()
        access_token = f"gh_at_{secrets.token_urlsafe(32)}"
        refresh_token = f"gh_rt_{secrets.token_urlsafe(32)}"
        store = get_oauth_store()

        store.save_token(
            hash_secret(access_token),
            {
                "token_type": "access",
                "client_id": client_id,
                "owner_email": owner_email,
                "scope": scope,
                "expires_at": now + ACCESS_TOKEN_TTL_SECONDS,
            },
        )
        store.save_token(
            hash_secret(refresh_token),
            {
                "token_type": "refresh",
                "client_id": client_id,
                "owner_email": owner_email,
                "scope": scope,
                "expires_at": now + REFRESH_TOKEN_TTL_SECONDS,
            },
        )
        return JSONResponse(
            status_code=200,
            content={
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_TTL_SECONDS,
                "refresh_token": refresh_token,
                "scope": scope,
            },
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @router.get("/login", response_class=HTMLResponse)
    async def login_get() -> HTMLResponse:
        if not is_oauth_mode():
            return RedirectResponse(url="/", status_code=302)  # type: ignore[return-value]
        if not get_oauth_passcode():
            return HTMLResponse(
                content=_render_error_page(
                    "Login Not Configured",
                    "MCP_OAUTH_PASSCODE is not configured on the server.",
                ),
                status_code=503,
            )
        page = _render_auth_page(
            title="Sign in to GCP Capacity Hunter",
            subtitle="Use your authorized email and Connector Access Code to access the Web Dashboard.",
            action_url="/login",
            csrf_token=create_csrf_token(),
            submit_label="Sign In",
            email_prefill=os.getenv("DEFAULT_USER_EMAIL", ""),
            show_deny_button=False,
        )
        return HTMLResponse(content=page, status_code=200)

    @router.post("/login", response_class=HTMLResponse)
    async def login_post(request: Request) -> HTMLResponse:
        if not is_oauth_mode():
            return RedirectResponse(url="/", status_code=302)  # type: ignore[return-value]
        expected_passcode = get_oauth_passcode()
        if not expected_passcode:
            return HTMLResponse(
                content=_render_error_page(
                    "Login Not Configured",
                    "MCP_OAUTH_PASSCODE is not configured on the server.",
                ),
                status_code=503,
            )

        form = await _parse_form_or_json(request)
        email = form.get("email", "").strip().lower()
        passcode = form.get("passcode", "").strip()

        def _rerender(msg: str, status_code: int) -> HTMLResponse:
            return HTMLResponse(
                content=_render_auth_page(
                    title="Sign in to GCP Capacity Hunter",
                    subtitle="Use your authorized email and Connector Access Code to access the Web Dashboard.",
                    action_url="/login",
                    csrf_token=create_csrf_token(),
                    submit_label="Sign In",
                    error_message=msg,
                    email_prefill=email,
                    show_deny_button=False,
                ),
                status_code=status_code,
            )

        if not verify_csrf_token(form.get("csrf_token", "")):
            return _rerender("Session expired or invalid CSRF token. Please try again.", 400)
        if not is_valid_email(email):
            return _rerender("Please enter a valid email address.", 400)
        if not is_email_allowed(email):
            return _rerender(f"Email '{email}' is not in MCP_ALLOWED_EMAILS for this project.", 403)
        if not hmac.compare_digest(passcode, expected_passcode):
            return _rerender("Invalid Connector Access Code.", 401)

        cookie_val = create_session_cookie_value(email)
        is_https = get_external_base_url(request).startswith("https://")
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/",
        )
        return resp  # type: ignore[return-value]

    @router.post("/logout")
    async def logout_post() -> RedirectResponse:
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return resp

    return router
