import base64
from datetime import datetime, timezone
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import socket
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from google.auth.transport import requests as google_requests
from google.cloud import firestore
from google.oauth2 import id_token as google_id_token
import httpx
import jwt

SESSION_COOKIE_NAME = "gpu_hunter_session"
ACCESS_TOKEN_TTL_SECONDS = 24 * 3600
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 300
SSO_STATE_TTL_SECONDS = 600
CSRF_TTL_SECONDS = 900
SESSION_TTL_SECONDS = 24 * 3600
CIMD_CACHE_TTL_SECONDS = 24 * 3600
CIMD_MAX_BYTES = 32 * 1024
OIDC_DISCOVERY_CACHE_TTL_SECONDS = 3600

GOOGLE_ISSUER = "https://accounts.google.com"
DEFAULT_STATIC_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

_INTERNAL_BRIDGE_SECRET = secrets.token_urlsafe(32)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_oauth_store: "OAuthStore | None" = None
_oidc_discovery_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_gateway_token_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_ALLOWED_EMAILS_CACHE_TTL_SECONDS = 5
_allowed_emails_cache: tuple[float, tuple[str, str], dict[str, Any]] | None = None


def is_oauth_mode() -> bool:
    return os.getenv("MCP_AUTH_MODE", "iam").strip().lower() == "oauth"


def get_oauth_passcode() -> str:
    return os.getenv("MCP_OAUTH_PASSCODE", "").strip()


def get_oidc_client_id() -> str:
    return os.getenv("OIDC_CLIENT_ID", "").strip()


def get_oidc_client_secret() -> str:
    return os.getenv("OIDC_CLIENT_SECRET", "").strip()


def get_oidc_issuer_url() -> str:
    configured = os.getenv("OIDC_ISSUER_URL", "").strip().rstrip("/")
    if configured:
        return configured
    if get_oidc_client_id():
        return GOOGLE_ISSUER
    return ""


def is_oidc_sso_configured() -> bool:
    return bool(get_oidc_issuer_url() and get_oidc_client_id() and get_oidc_client_secret())


def is_google_oidc_issuer(issuer: str | None = None) -> bool:
    iss = (issuer if issuer is not None else get_oidc_issuer_url()).strip().rstrip("/")
    return iss in (GOOGLE_ISSUER, "accounts.google.com", "https://accounts.google.com")


def is_any_connector_auth_configured() -> bool:
    return is_oidc_sso_configured() or bool(get_oauth_passcode())


def get_env_allowed_emails() -> set[str]:
    raw = os.getenv("MCP_ALLOWED_EMAILS", "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def get_admin_emails() -> set[str]:
    explicit = {item.strip().lower() for item in os.getenv("MCP_ADMIN_EMAILS", "").split(",") if item.strip()}
    if explicit:
        return explicit
    default_u = os.getenv("DEFAULT_USER_EMAIL", "").strip().lower()
    if default_u:
        return {default_u}
    if not is_oauth_mode():
        return {"developer@local"}
    return set()


def is_admin_email(email: str) -> bool:
    normalized = (email or "").strip().lower()
    return bool(normalized and normalized in get_admin_emails())


def _get_allowed_users_overrides() -> dict[str, Any]:
    global _allowed_emails_cache
    store = _oauth_store
    if store is None:
        if not (os.getenv("FIRESTORE_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")):
            return {"added_emails": [], "revoked_emails": []}
        try:
            store = get_oauth_store()
        except Exception:
            return {"added_emails": [], "revoked_emails": []}

    if store.use_memory:
        return store.get_allowed_users_config()

    now = time.time()
    cache_env_key = (os.getenv("MCP_ALLOWED_EMAILS", ""), os.getenv("FIRESTORE_DATABASE", ""))
    if _allowed_emails_cache and _allowed_emails_cache[0] > now and _allowed_emails_cache[1] == cache_env_key:
        return _allowed_emails_cache[2]

    try:
        cfg = store.get_allowed_users_config()
        _allowed_emails_cache = (now + _ALLOWED_EMAILS_CACHE_TTL_SECONDS, cache_env_key, cfg)
        return cfg
    except Exception:
        if _allowed_emails_cache and _allowed_emails_cache[1] == cache_env_key:
            return _allowed_emails_cache[2]
        return {"added_emails": [], "revoked_emails": []}


def get_allowed_emails() -> set[str]:
    env_emails = get_env_allowed_emails()
    overrides = _get_allowed_users_overrides()
    added = {str(e).strip().lower() for e in (overrides.get("added_emails") or []) if str(e).strip()}
    revoked = {str(e).strip().lower() for e in (overrides.get("revoked_emails") or []) if str(e).strip()}
    return (env_emails - revoked) | added


PASSCODE_PBKDF2_ITERATIONS = 200_000


def generate_user_passcode() -> str:
    return secrets.token_urlsafe(18)


def hash_user_passcode(passcode: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt, PASSCODE_PBKDF2_ITERATIONS)
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"pbkdf2_sha256${PASSCODE_PBKDF2_ITERATIONS}${salt_b64}${dk_b64}"


def verify_passcode_hash(passcode: str, encoded_hash: str) -> bool:
    if not passcode or not encoded_hash:
        return False
    try:
        algo, iter_str, salt_b64, dk_b64 = encoded_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        if iterations < 10_000 or iterations > 2_000_000:
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected_dk = base64.urlsafe_b64decode(dk_b64.encode("ascii"))
        computed_dk = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(computed_dk, expected_dk)
    except Exception:
        return False


def has_personal_passcode(email: str) -> bool:
    normalized = (email or "").strip().lower()
    if not normalized:
        return False
    overrides = _get_allowed_users_overrides()
    entry = (overrides.get("user_passcodes") or {}).get(normalized)
    return bool(isinstance(entry, dict) and entry.get("hash"))


def verify_user_passcode(email: str, passcode: str) -> bool:
    """
    Verifies a user's Connector Access Code.
    If the email has a per-user PBKDF2-SHA256 hash stored in Firestore, ONLY that user's
    personal code is accepted (preventing impersonation via the deployer's shared code
    or via another teammate's code). Otherwise falls back to MCP_OAUTH_PASSCODE.
    """
    if not passcode:
        return False
    normalized = (email or "").strip().lower()
    if not normalized:
        return False

    overrides = _get_allowed_users_overrides()
    entry = (overrides.get("user_passcodes") or {}).get(normalized)
    if isinstance(entry, dict) and entry.get("hash"):
        return verify_passcode_hash(passcode, str(entry["hash"]))

    expected_shared = get_oauth_passcode()
    return bool(expected_shared and hmac.compare_digest(passcode, expected_shared))


def get_allowed_domains() -> set[str]:
    raw = os.getenv("OIDC_ALLOWED_DOMAINS", "")
    return {item.strip().lower().lstrip("@") for item in raw.split(",") if item.strip()}


def get_trusted_gateway_sa_email() -> str:
    return os.getenv("TRUSTED_GATEWAY_SA_EMAIL", "").strip().lower()


def get_trusted_scheduler_sa_email() -> str:
    return os.getenv("TRUSTED_SCHEDULER_SA_EMAIL", "").strip().lower()


def get_internal_bridge_secret() -> str:
    return _INTERNAL_BRIDGE_SECRET


def _get_signing_key() -> bytes:
    raw_session = os.getenv("MCP_SESSION_SECRET", "").strip()
    if raw_session == "__AUTO__":
        raw_session = ""
    secret = (
        raw_session
        or get_oidc_client_secret()
        or get_oauth_passcode()
    )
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


def _create_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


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


def is_email_allowed(
    email: str,
    *,
    hosted_domain: str | None = None,
    require_hosted_domain: bool = False,
) -> bool:
    normalized = (email or "").strip().lower()
    if not is_valid_email(normalized):
        return False

    allowed_domains = get_allowed_domains()
    if allowed_domains:
        email_domain = normalized.rsplit("@", 1)[-1]
        if email_domain not in allowed_domains:
            return False
        if require_hosted_domain:
            hd = (hosted_domain or "").strip().lower()
            if not hd or hd not in allowed_domains:
                return False

    allowed_emails = get_allowed_emails()
    if allowed_emails and normalized not in allowed_emails:
        return False

    return True


def _sign_payload(payload_dict: dict[str, Any]) -> str:
    key = _get_signing_key()
    if not key:
        raise RuntimeError(
            "Signing key is unavailable because neither MCP_SESSION_SECRET, OIDC_CLIENT_SECRET, "
            "nor MCP_OAUTH_PASSCODE is configured."
        )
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


def is_cimd_client_id(client_id: str) -> bool:
    if not client_id or not client_id.startswith("https://"):
        return False
    try:
        parsed = urlparse(client_id)
    except Exception:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    if parsed.fragment or parsed.username or parsed.password:
        return False
    if not parsed.path or parsed.path == "/":
        return False
    if parsed.port not in (None, 443):
        return False
    return True


def _is_public_routable_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return ip.is_global


def _validate_ssrf_safe_https_url(url: str) -> bool:
    if not is_cimd_client_id(url):
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "metadata.google.internal") or host.endswith(".internal") or host.endswith(".local"):
        return False
    # Reject raw IP literals unless strictly public
    try:
        ipaddress.ip_address(host)
        return _is_public_routable_ip(host)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr or not _is_public_routable_ip(str(sockaddr[0])):
            return False
    return True


def _fetch_cimd_document(client_id: str) -> dict[str, Any] | None:
    """Fetches and validates an OAuth Client ID Metadata Document (MCP 2026-07-28 CIMD) with SSRF checks."""
    if not _validate_ssrf_safe_https_url(client_id):
        return None
    try:
        with httpx.Client(timeout=5.0, follow_redirects=False) as http_client:
            resp = http_client.get(
                client_id,
                headers={"Accept": "application/json", "User-Agent": "CapacityHunter-MCP-OAuth/1.0"},
            )
            if resp.status_code != 200:
                return None
            if len(resp.content) > CIMD_MAX_BYTES:
                return None
            doc = resp.json()
    except Exception:
        return None

    if not isinstance(doc, dict):
        return None
    # Spec requires exact character-for-character match between URL and document client_id
    if doc.get("client_id") != client_id:
        return None
    redirect_uris = doc.get("redirect_uris")
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return None
    if not all(isinstance(u, str) and validate_redirect_uri(u) for u in redirect_uris):
        return None
    auth_method = str(doc.get("token_endpoint_auth_method") or "none").strip()
    if auth_method != "none":
        return None

    return {
        "client_id": client_id,
        "client_name": str(doc.get("client_name") or urlparse(client_id).hostname or "MCP Client")[:120],
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": doc.get("grant_types") or ["authorization_code", "refresh_token"],
        "response_types": doc.get("response_types") or ["code"],
        "scope": str(doc.get("scope") or "mcp:tools"),
        "is_cimd": True,
        "cimd_expires_at": time.time() + CIMD_CACHE_TTL_SECONDS,
    }


def _get_static_client(client_id: str) -> dict[str, Any] | None:
    configured_id = os.getenv("MCP_STATIC_CLIENT_ID", "").strip()
    if not configured_id or not hmac.compare_digest(client_id, configured_id):
        return None
    configured_secret = os.getenv("MCP_STATIC_CLIENT_SECRET", "").strip()
    raw_redirects = os.getenv("MCP_STATIC_REDIRECT_URIS", "").strip()
    if raw_redirects:
        redirects = [u.strip() for u in raw_redirects.split(",") if u.strip() and validate_redirect_uri(u.strip())]
    else:
        redirects = list(DEFAULT_STATIC_REDIRECT_URIS)
    record: dict[str, Any] = {
        "client_id": configured_id,
        "client_name": os.getenv("MCP_STATIC_CLIENT_NAME", "Configured OAuth Client").strip() or "Configured OAuth Client",
        "redirect_uris": redirects,
        "token_endpoint_auth_method": "client_secret_post" if configured_secret else "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "mcp:tools offline_access",
        "is_static": True,
    }
    if configured_secret:
        record["client_secret_hash"] = hash_secret(configured_secret)
    return record


def resolve_oauth_client(client_id: str) -> dict[str, Any] | None:
    """Resolves a client via pre-registered static config, DCR store, or CIMD HTTPS metadata document."""
    cid = (client_id or "").strip()
    if not cid:
        return None

    static_client = _get_static_client(cid)
    if static_client:
        return static_client

    store = get_oauth_store()
    if is_cimd_client_id(cid):
        cache_key = f"cimd_{hash_secret(cid)}"
        cached = store.get_client(cache_key)
        if cached and float(cached.get("cimd_expires_at", 0)) > time.time():
            return cached
        fetched = _fetch_cimd_document(cid)
        if fetched:
            store.save_client(cache_key, fetched)
            return fetched
        if cached:
            return cached
        return None

    return store.get_client(cid)


def _get_oidc_discovery(issuer_url: str) -> dict[str, Any]:
    issuer = issuer_url.strip().rstrip("/")
    now = time.time()
    cached = _oidc_discovery_cache.get(issuer)
    if cached and cached[0] > now:
        return cached[1]

    if is_google_oidc_issuer(issuer):
        fallback = {
            "issuer": GOOGLE_ISSUER,
            "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_endpoint": "https://oauth2.googleapis.com/token",
            "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
        }
        try:
            with httpx.Client(timeout=5.0) as http_client:
                resp = http_client.get(f"{GOOGLE_ISSUER}/.well-known/openid-configuration")
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("authorization_endpoint") and data.get("token_endpoint"):
                        _oidc_discovery_cache[issuer] = (now + OIDC_DISCOVERY_CACHE_TTL_SECONDS, data)
                        return data
        except Exception:
            pass
        _oidc_discovery_cache[issuer] = (now + 300, fallback)
        return fallback

    with httpx.Client(timeout=5.0) as http_client:
        resp = http_client.get(f"{issuer}/.well-known/openid-configuration")
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not data.get("authorization_endpoint") or not data.get("token_endpoint"):
            raise RuntimeError("Invalid OIDC discovery document from upstream issuer.")
        _oidc_discovery_cache[issuer] = (now + OIDC_DISCOVERY_CACHE_TTL_SECONDS, data)
        return data


def _exchange_upstream_oidc_code(
    *,
    token_endpoint: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict[str, Any]:
    with httpx.Client(timeout=10.0) as http_client:
        resp = http_client.post(
            token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": get_oidc_client_id(),
                "client_secret": get_oidc_client_secret(),
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("Invalid token response from upstream OIDC provider.")
        return data


def _verify_upstream_id_token(
    raw_id_token: str,
    *,
    issuer_url: str,
    discovery: dict[str, Any],
    expected_nonce: str,
) -> dict[str, Any]:
    client_id = get_oidc_client_id()
    if is_google_oidc_issuer(issuer_url):
        payload = google_id_token.verify_oauth2_token(
            raw_id_token,
            google_requests.Request(),
            audience=client_id,
        )
        if payload.get("iss") not in (GOOGLE_ISSUER, "accounts.google.com"):
            raise ValueError("Unexpected Google ID token issuer.")
    else:
        jwks_uri = str(discovery.get("jwks_uri") or "")
        if not jwks_uri:
            raise ValueError("OIDC discovery document is missing jwks_uri.")
        jwk_client = jwt.PyJWKClient(jwks_uri)
        signing_key = jwk_client.get_signing_key_from_jwt(raw_id_token)
        payload = jwt.decode(
            raw_id_token,
            signing_key.key,
            algorithms=["RS256", "ES256", "PS256"],
            audience=client_id,
            issuer=str(discovery.get("issuer") or issuer_url),
        )

    token_nonce = str(payload.get("nonce") or "")
    if not expected_nonce or not hmac.compare_digest(token_nonce, expected_nonce):
        raise ValueError("OIDC nonce verification failed.")
    if payload.get("email_verified") is not True:
        raise ValueError("Upstream identity provider did not confirm email_verified=true.")
    return payload


def _verify_trusted_google_sa_token(
    token: str,
    trusted_sa: str,
    expected_audience: str | None = None,
) -> dict[str, Any] | None:
    if not trusted_sa or not token or token.count(".") != 2:
        return None

    cache_key = hash_secret(f"{trusted_sa}:{token}:{expected_audience or ''}")
    now = time.time()
    cached = _gateway_token_cache.get(cache_key)
    if cached and cached[0] > now:
        return cached[1]

    try:
        payload = google_id_token.verify_oauth2_token(
            token,
            google_requests.Request(),
            audience=expected_audience or None,
        )
        if payload.get("iss") not in (GOOGLE_ISSUER, "accounts.google.com"):
            return None
        if not payload.get("email_verified"):
            return None
        email = str(payload.get("email", "")).strip().lower()
        if not hmac.compare_digest(email, trusted_sa):
            return None
        exp = float(payload.get("exp", now + 60))
        ttl_until = min(exp - 5, now + 300)
        if ttl_until > now:
            if len(_gateway_token_cache) > 128:
                _gateway_token_cache.clear()
            _gateway_token_cache[cache_key] = (ttl_until, payload)
        return payload
    except Exception:
        return None


def verify_trusted_gateway_token(token: str, expected_audience: str | None = None) -> dict[str, Any] | None:
    """Verifies a Google OIDC identity token minted by GCP API Gateway's service account."""
    return _verify_trusted_google_sa_token(
        token=token,
        trusted_sa=get_trusted_gateway_sa_email(),
        expected_audience=expected_audience,
    )


def verify_trusted_scheduler_token(token: str, expected_audience: str | None = None) -> dict[str, Any] | None:
    """Verifies a Google OIDC identity token minted by Cloud Scheduler's dedicated service account."""
    return _verify_trusted_google_sa_token(
        token=token,
        trusted_sa=get_trusted_scheduler_sa_email(),
        expected_audience=expected_audience,
    )


class OAuthStore:
    """Firestore-backed (with in-memory test fallback) storage for OAuth 2.1 clients, codes, SSO states, and tokens."""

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
            self._sso_states: dict[str, dict[str, Any]] = {}
            self._allowed_users_config: dict[str, Any] = {
                "added_emails": [],
                "revoked_emails": [],
                "user_passcodes": {},
            }
        else:
            resolved = project_id or os.getenv("FIRESTORE_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")
            db_name = database or os.getenv("FIRESTORE_DATABASE", "gcp-capacity-hunter")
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

    def save_sso_state(self, state_hash: str, data: dict[str, Any]) -> None:
        if self.use_memory:
            self._sso_states[state_hash] = dict(data)
            return
        self.client.collection("oauth_sso_states").document(state_hash).set(data)

    def consume_sso_state(self, state_hash: str) -> dict[str, Any] | None:
        if self.use_memory:
            item = self._sso_states.pop(state_hash, None)
            return dict(item) if item else None

        ref = self.client.collection("oauth_sso_states").document(state_hash)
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

    @staticmethod
    def _normalize_user_passcodes(raw: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            email = str(k).strip().lower()
            if not email or not isinstance(v, dict):
                continue
            pw_hash = str(v.get("hash") or "").strip()
            if not pw_hash:
                continue
            out[email] = {
                "hash": pw_hash,
                "updated_at": v.get("updated_at") or v.get("created_at"),
                "updated_by": v.get("updated_by") or v.get("created_by"),
            }
        return out

    def get_allowed_users_config(self) -> dict[str, Any]:
        if self.use_memory:
            cfg = self._allowed_users_config
            return {
                "added_emails": list(cfg.get("added_emails") or []),
                "revoked_emails": list(cfg.get("revoked_emails") or []),
                "user_passcodes": self._normalize_user_passcodes(cfg.get("user_passcodes")),
                "user_roles": dict(cfg.get("user_roles") or {}),
                "updated_at": cfg.get("updated_at"),
                "updated_by": cfg.get("updated_by"),
            }
        snap = self.client.collection("app_config").document("authorized_users").get()
        if not snap.exists:
            return {"added_emails": [], "revoked_emails": [], "user_passcodes": {}, "user_roles": {}}
        data = snap.to_dict() or {}
        raw_roles = data.get("user_roles") or {}
        norm_roles = {
            str(k).strip().lower(): str(v).strip().upper()
            for k, v in raw_roles.items()
            if isinstance(k, str) and str(k).strip() and str(v).strip().upper() in ("VIEWER", "REQUESTER", "APPROVER", "ADMIN")
        }
        return {
            "added_emails": [str(e).strip().lower() for e in (data.get("added_emails") or []) if str(e).strip()],
            "revoked_emails": [str(e).strip().lower() for e in (data.get("revoked_emails") or []) if str(e).strip()],
            "user_passcodes": self._normalize_user_passcodes(data.get("user_passcodes")),
            "user_roles": norm_roles,
            "updated_at": data.get("updated_at"),
            "updated_by": data.get("updated_by"),
        }

    def set_user_role(self, email: str, role: str, actor_email: str = "") -> dict[str, Any]:
        """Persists an explicit RBAC role (VIEWER | REQUESTER | APPROVER | ADMIN) for a user."""
        global _allowed_emails_cache
        target = email.strip().lower()
        norm_role = role.strip().upper()
        if norm_role not in ("VIEWER", "REQUESTER", "APPROVER", "ADMIN"):
            raise ValueError(f"Unsupported role '{role}'. Must be VIEWER, REQUESTER, APPROVER, or ADMIN.")
        actor = actor_email.strip().lower()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        if self.use_memory:
            roles = dict(self._allowed_users_config.get("user_roles") or {})
            roles[target] = norm_role
            self._allowed_users_config = {
                **self._allowed_users_config,
                "user_roles": roles,
                "updated_at": now_iso,
                "updated_by": actor,
            }
            _allowed_emails_cache = None
            return dict(self._allowed_users_config)

        ref = self.client.collection("app_config").document("authorized_users")
        snap = ref.get()
        existing = snap.to_dict() if snap.exists else {}
        roles = dict(existing.get("user_roles") or {})
        roles[target] = norm_role
        updated = {
            **existing,
            "user_roles": roles,
            "updated_at": now_iso,
            "updated_by": actor,
        }
        ref.set(updated, merge=True)
        _allowed_emails_cache = None
        return updated

    def add_allowed_email(
        self,
        email: str,
        actor_email: str = "",
        passcode_hash: str | None = None,
    ) -> dict[str, Any]:
        global _allowed_emails_cache
        target = email.strip().lower()
        actor = actor_email.strip().lower()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        if self.use_memory:
            added = list(self._allowed_users_config.get("added_emails") or [])
            revoked = [e for e in (self._allowed_users_config.get("revoked_emails") or []) if e != target]
            user_passcodes = self._normalize_user_passcodes(self._allowed_users_config.get("user_passcodes"))
            if target not in added:
                added.append(target)
            if passcode_hash:
                user_passcodes[target] = {"hash": passcode_hash, "updated_at": now_iso, "updated_by": actor}
            self._allowed_users_config = {
                "added_emails": sorted(set(added)),
                "revoked_emails": sorted(set(revoked)),
                "user_passcodes": user_passcodes,
                "updated_at": now_iso,
                "updated_by": actor,
            }
            _allowed_emails_cache = None
            return dict(self._allowed_users_config)

        ref = self.client.collection("app_config").document("authorized_users")
        transaction = self.client.transaction()

        @firestore.transactional
        def _txn(tx: Any) -> dict[str, Any]:
            snap = ref.get(transaction=tx)
            existing = snap.to_dict() if snap.exists else {}
            added = {str(e).strip().lower() for e in (existing.get("added_emails") or []) if str(e).strip()}
            revoked = {str(e).strip().lower() for e in (existing.get("revoked_emails") or []) if str(e).strip()}
            user_passcodes = self._normalize_user_passcodes(existing.get("user_passcodes"))
            added.add(target)
            revoked.discard(target)
            if passcode_hash:
                user_passcodes[target] = {"hash": passcode_hash, "updated_at": now_iso, "updated_by": actor}
            updated = {
                "added_emails": sorted(added),
                "revoked_emails": sorted(revoked),
                "user_passcodes": user_passcodes,
                "updated_at": now_iso,
                "updated_by": actor,
            }
            tx.set(ref, updated)
            return updated

        result = _txn(transaction)
        _allowed_emails_cache = None
        return result

    def set_user_passcode_hash(
        self,
        email: str,
        passcode_hash: str,
        actor_email: str = "",
    ) -> dict[str, Any]:
        global _allowed_emails_cache
        target = email.strip().lower()
        actor = actor_email.strip().lower()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        if self.use_memory:
            user_passcodes = self._normalize_user_passcodes(self._allowed_users_config.get("user_passcodes"))
            user_passcodes[target] = {"hash": passcode_hash, "updated_at": now_iso, "updated_by": actor}
            self._allowed_users_config = {
                "added_emails": sorted(set(self._allowed_users_config.get("added_emails") or [])),
                "revoked_emails": sorted(set(self._allowed_users_config.get("revoked_emails") or [])),
                "user_passcodes": user_passcodes,
                "updated_at": now_iso,
                "updated_by": actor,
            }
            _allowed_emails_cache = None
            return dict(self._allowed_users_config)

        ref = self.client.collection("app_config").document("authorized_users")
        transaction = self.client.transaction()

        @firestore.transactional
        def _txn(tx: Any) -> dict[str, Any]:
            snap = ref.get(transaction=tx)
            existing = snap.to_dict() if snap.exists else {}
            added = {str(e).strip().lower() for e in (existing.get("added_emails") or []) if str(e).strip()}
            revoked = {str(e).strip().lower() for e in (existing.get("revoked_emails") or []) if str(e).strip()}
            user_passcodes = self._normalize_user_passcodes(existing.get("user_passcodes"))
            user_passcodes[target] = {"hash": passcode_hash, "updated_at": now_iso, "updated_by": actor}
            updated = {
                "added_emails": sorted(added),
                "revoked_emails": sorted(revoked),
                "user_passcodes": user_passcodes,
                "updated_at": now_iso,
                "updated_by": actor,
            }
            tx.set(ref, updated)
            return updated

        result = _txn(transaction)
        _allowed_emails_cache = None
        return result

    def remove_allowed_email(self, email: str, actor_email: str = "", *, in_env: bool = False) -> dict[str, Any]:
        global _allowed_emails_cache
        target = email.strip().lower()
        actor = actor_email.strip().lower()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        if self.use_memory:
            added = [e for e in (self._allowed_users_config.get("added_emails") or []) if e != target]
            revoked = set(self._allowed_users_config.get("revoked_emails") or [])
            user_passcodes = self._normalize_user_passcodes(self._allowed_users_config.get("user_passcodes"))
            user_passcodes.pop(target, None)
            if in_env:
                revoked.add(target)
            self._allowed_users_config = {
                "added_emails": sorted(set(added)),
                "revoked_emails": sorted(revoked),
                "user_passcodes": user_passcodes,
                "updated_at": now_iso,
                "updated_by": actor,
            }
            _allowed_emails_cache = None
            return dict(self._allowed_users_config)

        ref = self.client.collection("app_config").document("authorized_users")
        transaction = self.client.transaction()

        @firestore.transactional
        def _txn(tx: Any) -> dict[str, Any]:
            snap = ref.get(transaction=tx)
            existing = snap.to_dict() if snap.exists else {}
            added = {str(e).strip().lower() for e in (existing.get("added_emails") or []) if str(e).strip()}
            revoked = {str(e).strip().lower() for e in (existing.get("revoked_emails") or []) if str(e).strip()}
            user_passcodes = self._normalize_user_passcodes(existing.get("user_passcodes"))
            added.discard(target)
            user_passcodes.pop(target, None)
            if in_env:
                revoked.add(target)
            updated = {
                "added_emails": sorted(added),
                "revoked_emails": sorted(revoked),
                "user_passcodes": user_passcodes,
                "updated_at": now_iso,
                "updated_by": actor,
            }
            tx.set(ref, updated)
            return updated

        result = _txn(transaction)
        _allowed_emails_cache = None
        return result


def get_oauth_store() -> OAuthStore:
    global _oauth_store
    if _oauth_store is None:
        _oauth_store = OAuthStore()
    return _oauth_store


def set_oauth_store(store: OAuthStore | None) -> None:
    global _oauth_store, _allowed_emails_cache
    _oauth_store = store
    _allowed_emails_cache = None


def clear_auth_caches() -> None:
    global _allowed_emails_cache
    _oidc_discovery_cache.clear()
    _gateway_token_cache.clear()
    _allowed_emails_cache = None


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
            "auth_method": str(token_record.get("auth_method") or "oauth"),
            "scope": token_record.get("scope", "mcp:tools"),
            "client_id": token_record.get("client_id", ""),
        }

    # Secondary check for local Claude Desktop / Claude Code bridge using gcloud OIDC ID tokens
    if token.count(".") == 2:
        try:
            payload = google_id_token.verify_oauth2_token(token, google_requests.Request())
            if payload.get("iss") not in (GOOGLE_ISSUER, "accounts.google.com"):
                return None
            if not payload.get("email_verified"):
                return None
            email = str(payload.get("email", "")).strip().lower()
            # Never treat the API Gateway's own service account token as an end-user identity
            trusted_gw = get_trusted_gateway_sa_email()
            if trusted_gw and hmac.compare_digest(email, trusted_gw):
                return None
            if email.endswith(".gserviceaccount.com") and email not in get_allowed_emails():
                return None
            hosted_domain = payload.get("hd")
            if not is_email_allowed(
                email,
                hosted_domain=str(hosted_domain) if hosted_domain else None,
                require_hosted_domain=bool(get_allowed_domains()),
            ):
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
    client = resolve_oauth_client(client_id)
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
    sso_enabled: bool = False,
    sso_label: str = "Sign in with Google",
    passcode_enabled: bool = True,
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

    sso_section = ""
    if sso_enabled:
        sso_deny = deny_html if not passcode_enabled else ""
        sso_section = f"""
    <form method="POST" action="{html.escape(action_url, quote=True)}" class="sso-form">
      <input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}" />
      {hidden_html}
      <div class="actions">
        <button type="submit" name="action" value="sso" class="btn-sso">{html.escape(sso_label)}</button>
        {sso_deny}
      </div>
    </form>"""

    divider_html = (
        '<div class="divider"><span>or continue with access code</span></div>'
        if (sso_enabled and passcode_enabled)
        else ""
    )

    passcode_section = ""
    if passcode_enabled:
        passcode_section = f"""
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
    </form>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} — Capacity Hunter</title>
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
    .btn-sso {{
      background: #f8fafc;
      color: #0f172a;
      border: 1px solid #cbd5e1;
    }}
    .btn-sso:hover {{ background: #e2e8f0; }}
    .btn-primary {{ background: var(--accent); color: #062133; }}
    .btn-primary:hover {{ background: var(--accent-hover); }}
    .btn-secondary {{ background: transparent; border: 1px solid var(--border); color: var(--muted); flex: 0 0 auto; }}
    .btn-secondary:hover {{ color: var(--text); border-color: #475569; }}
    .divider {{
      display: flex;
      align-items: center;
      text-align: center;
      color: var(--muted);
      font-size: 0.78rem;
      margin: 18px 0 14px;
    }}
    .divider::before, .divider::after {{
      content: "";
      flex: 1;
      border-bottom: 1px solid var(--border);
    }}
    .divider span {{ padding: 0 10px; }}
    .foot {{ margin-top: 16px; font-size: 0.78rem; color: var(--muted); line-height: 1.4; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    <p class="sub">{html.escape(subtitle)}</p>
    {badge_html}
    {error_html}
    {sso_section}
    {divider_html}
    {passcode_section}
    <p class="foot">100% customer-hosted on Google Cloud. Proposals remain gated behind explicit human approval ($0 spend until accepted).</p>
  </div>
</body>
</html>"""


def _render_error_page(title: str, message: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} — Capacity Hunter</title>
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
            "scopes_supported": ["mcp:tools", "offline_access"],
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
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["mcp:tools", "offline_access"],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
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

        client = resolve_oauth_client(client_id) if client_id else None
        if not client:
            return None, "Unknown or missing client_id.", False
        if not redirect_uri or redirect_uri not in client.get("redirect_uris", []):
            return None, "redirect_uri is missing or does not match registered redirect_uris.", False
        if response_type != "code":
            return client, "response_type must be 'code'.", True
        if not code_challenge or code_challenge_method != "S256":
            return client, "PKCE S256 (code_challenge and code_challenge_method=S256) is required.", True
        return client, None, True

    def _sso_button_label() -> str:
        return "Sign in with Google" if is_google_oidc_issuer() else "Sign in with Corporate SSO"

    def _start_upstream_sso(request: Request, pending_data: dict[str, Any]) -> RedirectResponse | HTMLResponse:
        issuer_url = get_oidc_issuer_url()
        try:
            discovery = _get_oidc_discovery(issuer_url)
        except Exception as exc:
            return HTMLResponse(
                content=_render_error_page("SSO Discovery Error", f"Failed to contact identity provider: {exc}"),
                status_code=502,
            )

        base = get_external_base_url(request)
        callback_uri = f"{base}/oauth/idp/callback"
        sso_state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(24)
        upstream_verifier, upstream_challenge = _create_pkce_pair()

        get_oauth_store().save_sso_state(
            hash_secret(sso_state),
            {
                **pending_data,
                "issuer_url": issuer_url,
                "callback_uri": callback_uri,
                "nonce": nonce,
                "upstream_code_verifier": upstream_verifier,
                "expires_at": time.time() + SSO_STATE_TTL_SECONDS,
            },
        )

        auth_params: dict[str, str] = {
            "client_id": get_oidc_client_id(),
            "redirect_uri": callback_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": sso_state,
            "nonce": nonce,
            "code_challenge": upstream_challenge,
            "code_challenge_method": "S256",
        }
        if is_google_oidc_issuer(issuer_url):
            auth_params["prompt"] = "select_account"
            domains = sorted(get_allowed_domains())
            if len(domains) == 1:
                auth_params["hd"] = domains[0]

        auth_url = _append_query_params(str(discovery["authorization_endpoint"]), auth_params)
        return RedirectResponse(url=auth_url, status_code=302)

    @router.get("/oauth/authorize", response_class=HTMLResponse)
    async def authorize_get(request: Request) -> HTMLResponse:
        params = dict(request.query_params)
        base = get_external_base_url(request)
        client, err, safe_redirect = _validate_authorize_params(params)
        if err:
            if safe_redirect and client:
                target = _append_query_params(
                    params["redirect_uri"],
                    {
                        "error": "invalid_request",
                        "error_description": err,
                        "iss": base,
                        **({"state": params["state"]} if params.get("state") else {}),
                    },
                )
                return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]
            return HTMLResponse(content=_render_error_page("Authorization Error", err), status_code=400)

        if not is_any_connector_auth_configured():
            return HTMLResponse(
                content=_render_error_page(
                    "Connector Not Configured",
                    "Configure Corporate OIDC SSO (OIDC_CLIENT_ID / OIDC_CLIENT_SECRET) or MCP_OAUTH_PASSCODE.",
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
        sso_enabled = is_oidc_sso_configured()
        passcode_enabled = bool(get_oauth_passcode())
        subtitle = (
            "Verify your corporate identity to grant MCP tool access."
            if sso_enabled and not passcode_enabled
            else "Sign in to grant MCP tool access to your Capacity Hunter project."
        )

        page = _render_auth_page(
            title="Connect Claude to Capacity Hunter",
            subtitle=subtitle,
            action_url="/oauth/authorize",
            csrf_token=create_csrf_token(),
            submit_label="Approve & Connect",
            email_prefill=default_email,
            hidden_fields=hidden,
            show_deny_button=True,
            client_badge=f"App: {client_name} • Redirect: {redirect_host} • Scope: {scope}",
            sso_enabled=sso_enabled,
            sso_label=_sso_button_label(),
            passcode_enabled=passcode_enabled,
        )
        return HTMLResponse(content=page, status_code=200)

    @router.post("/oauth/authorize", response_class=HTMLResponse)
    async def authorize_post(request: Request) -> HTMLResponse:
        form = await _parse_form_or_json(request)
        params = {**dict(request.query_params), **form}
        base = get_external_base_url(request)
        client, err, safe_redirect = _validate_authorize_params(params)
        if err:
            if safe_redirect and client:
                target = _append_query_params(
                    params["redirect_uri"],
                    {
                        "error": "invalid_request",
                        "error_description": err,
                        "iss": base,
                        **({"state": params["state"]} if params.get("state") else {}),
                    },
                )
                return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]
            return HTMLResponse(content=_render_error_page("Authorization Error", err), status_code=400)

        if not is_any_connector_auth_configured():
            return HTMLResponse(
                content=_render_error_page(
                    "Connector Not Configured",
                    "Configure Corporate OIDC SSO or MCP_OAUTH_PASSCODE on the server.",
                ),
                status_code=503,
            )

        redirect_uri = params["redirect_uri"]
        state = params.get("state", "")
        action = params.get("action", "approve")
        sso_enabled = is_oidc_sso_configured()
        passcode_enabled = bool(get_oauth_passcode())

        if action == "deny":
            if not verify_csrf_token(params.get("csrf_token", "")):
                return HTMLResponse(content=_render_error_page("Invalid Session", "CSRF check failed."), status_code=400)
            target = _append_query_params(
                redirect_uri,
                {
                    "error": "access_denied",
                    "error_description": "User declined authorization.",
                    "iss": base,
                    **({"state": state} if state else {}),
                },
            )
            return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]

        if action == "sso":
            if not sso_enabled:
                return HTMLResponse(content=_render_error_page("SSO Unavailable", "OIDC SSO is not configured."), status_code=400)
            if not verify_csrf_token(params.get("csrf_token", "")):
                return HTMLResponse(content=_render_error_page("Invalid Session", "CSRF check failed."), status_code=400)
            return _start_upstream_sso(  # type: ignore[return-value]
                request,
                {
                    "flow": "mcp_oauth",
                    "client_id": params["client_id"],
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "code_challenge": params["code_challenge"],
                    "code_challenge_method": "S256",
                    "scope": params.get("scope") or "mcp:tools",
                    "resource": params.get("resource", ""),
                },
            )

        expected_passcode = get_oauth_passcode()
        if not expected_passcode:
            return HTMLResponse(
                content=_render_error_page(
                    "Corporate SSO Required",
                    "Passcode sign-in is disabled on this server. Please use Corporate SSO.",
                ),
                status_code=403,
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
        redirect_host = urlparse(redirect_uri).netloc
        client_name = (client or {}).get("client_name") or params["client_id"]
        scope = params.get("scope") or "mcp:tools"
        email = params.get("email", "").strip().lower()
        passcode = params.get("passcode", "").strip()
        badge = f"App: {client_name} • Redirect: {redirect_host} • Scope: {scope}"

        def _rerender(msg: str, status_code: int) -> HTMLResponse:
            return HTMLResponse(
                content=_render_auth_page(
                    title="Connect Claude to Capacity Hunter",
                    subtitle="Sign in to grant MCP tool access to your Capacity Hunter project.",
                    action_url="/oauth/authorize",
                    csrf_token=create_csrf_token(),
                    submit_label="Approve & Connect",
                    error_message=msg,
                    email_prefill=email,
                    hidden_fields=hidden,
                    show_deny_button=True,
                    client_badge=badge,
                    sso_enabled=sso_enabled,
                    sso_label=_sso_button_label(),
                    passcode_enabled=passcode_enabled,
                ),
                status_code=status_code,
            )

        if not verify_csrf_token(params.get("csrf_token", "")):
            return _rerender("Session expired or invalid CSRF token. Please try again.", 400)
        if not is_valid_email(email):
            return _rerender("Please enter a valid email address.", 400)
        if not is_email_allowed(email):
            return _rerender(f"Email '{email}' is not authorized for this project.", 403)
        if not verify_user_passcode(email, passcode):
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
                "auth_method": "per_user_passcode" if has_personal_passcode(email) else "oauth_passcode",
                "scope": scope,
                "resource": params.get("resource", ""),
                "expires_at": time.time() + AUTH_CODE_TTL_SECONDS,
            },
        )
        target = _append_query_params(
            redirect_uri,
            {
                "code": raw_code,
                "iss": base,
                **({"state": state} if state else {}),
            },
        )
        return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]

    @router.get("/oauth/idp/callback", response_class=HTMLResponse)
    async def idp_callback(request: Request) -> HTMLResponse:
        if not is_oidc_sso_configured():
            return HTMLResponse(
                content=_render_error_page("SSO Not Configured", "Corporate OIDC SSO is not enabled."),
                status_code=503,
            )

        q = request.query_params
        sso_state = q.get("state", "").strip()
        if not sso_state:
            return HTMLResponse(content=_render_error_page("Invalid Callback", "Missing SSO state parameter."), status_code=400)

        pending = get_oauth_store().consume_sso_state(hash_secret(sso_state))
        if not pending or float(pending.get("expires_at", 0)) <= time.time():
            return HTMLResponse(
                content=_render_error_page("Session Expired", "Sign-in session expired or was already used. Please retry."),
                status_code=400,
            )

        base = get_external_base_url(request)
        if q.get("error"):
            err_desc = q.get("error_description") or q.get("error") or "Sign-in was canceled."
            if pending.get("flow") == "mcp_oauth" and pending.get("redirect_uri"):
                target = _append_query_params(
                    str(pending["redirect_uri"]),
                    {
                        "error": "access_denied",
                        "error_description": str(err_desc),
                        "iss": base,
                        **({"state": str(pending["state"])} if pending.get("state") else {}),
                    },
                )
                return RedirectResponse(url=target, status_code=302)  # type: ignore[return-value]
            return HTMLResponse(content=_render_error_page("Sign-In Canceled", str(err_desc)), status_code=403)

        upstream_code = q.get("code", "").strip()
        if not upstream_code:
            return HTMLResponse(content=_render_error_page("Invalid Callback", "Missing authorization code."), status_code=400)

        issuer_url = str(pending.get("issuer_url") or get_oidc_issuer_url())
        try:
            discovery = _get_oidc_discovery(issuer_url)
            token_resp = _exchange_upstream_oidc_code(
                token_endpoint=str(discovery["token_endpoint"]),
                code=upstream_code,
                redirect_uri=str(pending["callback_uri"]),
                code_verifier=str(pending["upstream_code_verifier"]),
            )
            raw_id_token = str(token_resp.get("id_token") or "")
            if not raw_id_token:
                raise ValueError("Identity provider did not return an id_token.")
            claims = _verify_upstream_id_token(
                raw_id_token,
                issuer_url=issuer_url,
                discovery=discovery,
                expected_nonce=str(pending["nonce"]),
            )
        except Exception as exc:
            return HTMLResponse(
                content=_render_error_page("Identity Verification Failed", f"Could not verify corporate identity: {exc}"),
                status_code=401,
            )

        email = str(claims.get("email", "")).strip().lower()
        hosted_domain = claims.get("hd")
        require_hd = is_google_oidc_issuer(issuer_url) and bool(get_allowed_domains())
        if not is_email_allowed(
            email,
            hosted_domain=str(hosted_domain) if hosted_domain else None,
            require_hosted_domain=require_hd,
        ):
            return HTMLResponse(
                content=_render_error_page(
                    "Access Denied",
                    f"Account '{email}' is not permitted by this project's domain or user allowlist.",
                ),
                status_code=403,
            )

        if pending.get("flow") == "web_login":
            cookie_val = create_session_cookie_value(email)
            is_https = base.startswith("https://")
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

        raw_code = secrets.token_urlsafe(32)
        get_oauth_store().save_auth_code(
            hash_secret(raw_code),
            {
                "client_id": pending["client_id"],
                "redirect_uri": pending["redirect_uri"],
                "code_challenge": pending["code_challenge"],
                "code_challenge_method": "S256",
                "owner_email": email,
                "auth_method": "oidc_sso",
                "scope": pending.get("scope") or "mcp:tools",
                "resource": pending.get("resource", ""),
                "expires_at": time.time() + AUTH_CODE_TTL_SECONDS,
            },
        )
        target = _append_query_params(
            str(pending["redirect_uri"]),
            {
                "code": raw_code,
                "iss": base,
                **({"state": str(pending["state"])} if pending.get("state") else {}),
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
            auth_method = str(code_data.get("auth_method") or "oauth")
            return _issue_token_pair(
                client_id=client_id,
                owner_email=owner_email,
                scope=scope,
                auth_method=auth_method,
            )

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
            auth_method = str(rt_data.get("auth_method") or "oauth")
            return _issue_token_pair(
                client_id=effective_client_id,
                owner_email=owner_email,
                scope=scope,
                auth_method=auth_method,
            )

        return _oauth_error("unsupported_grant_type", f"Unsupported grant_type '{grant_type}'.")

    @router.post("/oauth/revoke")
    async def revoke_token(request: Request) -> JSONResponse:
        """RFC 7009 OAuth 2.0 Token Revocation."""
        form = await _parse_form_or_json(request)
        raw_token = form.get("token", "").strip()
        if raw_token:
            get_oauth_store().delete_token(hash_secret(raw_token))
        return JSONResponse(status_code=200, content={"revoked": True})

    def _issue_token_pair(
        *,
        client_id: str,
        owner_email: str,
        scope: str,
        auth_method: str = "oauth",
    ) -> JSONResponse:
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
                "auth_method": auth_method,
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
                "auth_method": auth_method,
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
        if not is_any_connector_auth_configured():
            return HTMLResponse(
                content=_render_error_page(
                    "Login Not Configured",
                    "Configure Corporate OIDC SSO or MCP_OAUTH_PASSCODE on the server.",
                ),
                status_code=503,
            )
        sso_enabled = is_oidc_sso_configured()
        passcode_enabled = bool(get_oauth_passcode())
        subtitle = (
            "Sign in with your corporate account to access the Capacity Hunter Dashboard."
            if sso_enabled and not passcode_enabled
            else "Sign in to access the Capacity Hunter Web Dashboard."
        )
        page = _render_auth_page(
            title="Sign in to Capacity Hunter",
            subtitle=subtitle,
            action_url="/login",
            csrf_token=create_csrf_token(),
            submit_label="Sign In",
            email_prefill=os.getenv("DEFAULT_USER_EMAIL", ""),
            show_deny_button=False,
            sso_enabled=sso_enabled,
            sso_label=_sso_button_label(),
            passcode_enabled=passcode_enabled,
        )
        return HTMLResponse(content=page, status_code=200)

    @router.post("/login", response_class=HTMLResponse)
    async def login_post(request: Request) -> HTMLResponse:
        if not is_oauth_mode():
            return RedirectResponse(url="/", status_code=302)  # type: ignore[return-value]
        if not is_any_connector_auth_configured():
            return HTMLResponse(
                content=_render_error_page(
                    "Login Not Configured",
                    "Configure Corporate OIDC SSO or MCP_OAUTH_PASSCODE on the server.",
                ),
                status_code=503,
            )

        form = await _parse_form_or_json(request)
        action = form.get("action", "approve")
        sso_enabled = is_oidc_sso_configured()
        passcode_enabled = bool(get_oauth_passcode())

        if action == "sso":
            if not sso_enabled:
                return HTMLResponse(content=_render_error_page("SSO Unavailable", "OIDC SSO is not configured."), status_code=400)
            if not verify_csrf_token(form.get("csrf_token", "")):
                return HTMLResponse(content=_render_error_page("Invalid Session", "CSRF check failed."), status_code=400)
            return _start_upstream_sso(request, {"flow": "web_login"})  # type: ignore[return-value]

        expected_passcode = get_oauth_passcode()
        if not expected_passcode:
            return HTMLResponse(
                content=_render_error_page(
                    "Corporate SSO Required",
                    "Passcode sign-in is disabled on this server. Please use Corporate SSO.",
                ),
                status_code=403,
            )

        email = form.get("email", "").strip().lower()
        passcode = form.get("passcode", "").strip()

        def _rerender(msg: str, status_code: int) -> HTMLResponse:
            return HTMLResponse(
                content=_render_auth_page(
                    title="Sign in to Capacity Hunter",
                    subtitle="Sign in to access the Capacity Hunter Web Dashboard.",
                    action_url="/login",
                    csrf_token=create_csrf_token(),
                    submit_label="Sign In",
                    error_message=msg,
                    email_prefill=email,
                    show_deny_button=False,
                    sso_enabled=sso_enabled,
                    sso_label=_sso_button_label(),
                    passcode_enabled=passcode_enabled,
                ),
                status_code=status_code,
            )

        if not verify_csrf_token(form.get("csrf_token", "")):
            return _rerender("Session expired or invalid CSRF token. Please try again.", 400)
        if not is_valid_email(email):
            return _rerender("Please enter a valid email address.", 400)
        if not is_email_allowed(email):
            return _rerender(f"Email '{email}' is not authorized for this project.", 403)
        if not verify_user_passcode(email, passcode):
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
