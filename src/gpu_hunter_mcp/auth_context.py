import base64
from contextvars import ContextVar
import json
import os
from fastapi import Request

CURRENT_AUTH_EMAIL: ContextVar[str | None] = ContextVar("current_auth_email", default=None)
CURRENT_CALL_SOURCE: ContextVar[str] = ContextVar("current_call_source", default="mcp_client")


def _decode_jwt_email(token: str) -> str | None:
    """Extracts email claim from a Google Cloud Run IAM / OIDC Bearer JWT."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        email = payload.get("email")
        return str(email).lower() if email else None
    except Exception:
        return None


def resolve_user_email(request: Request) -> str:
    """
    Resolves the authenticated caller's email:
    1. OAuth / middleware-verified request.state.authenticated_email
    2. Cloud Run IAP header (X-Goog-Authenticated-User-Email)
    3. Cloud Run IAM Bearer JWT email claim (Authorization: Bearer ...)
    4. Local / proxy fallback (DEFAULT_USER_EMAIL env var)
    """
    state_email = getattr(request.state, "authenticated_email", None)
    if state_email:
        return str(state_email).strip().lower()

    iap_header = request.headers.get("X-Goog-Authenticated-User-Email", "")
    if iap_header:
        # Format: "accounts.google.com:alice@company.com"
        return iap_header.split(":", 1)[-1].strip().lower()

    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        jwt_email = _decode_jwt_email(auth_header.split(" ", 1)[1].strip())
        if jwt_email:
            return jwt_email

    return os.getenv("DEFAULT_USER_EMAIL", "developer@local").strip().lower()
