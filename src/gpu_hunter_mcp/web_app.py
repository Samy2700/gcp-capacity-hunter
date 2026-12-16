from contextlib import asynccontextmanager
import hmac
from http.cookies import SimpleCookie
import os
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, CURRENT_CALL_SOURCE, resolve_user_email
from gpu_hunter_mcp.firestore_store import summarize_requests
from gpu_hunter_mcp.mcp_client_bridge import call_mcp_tool, format_exception_chain
from gpu_hunter_mcp.mcp_server import get_firestore_store, is_chat_approval_allowed, mcp
from gpu_hunter_mcp.oauth_provider import (
    SESSION_COOKIE_NAME,
    create_oauth_router,
    generate_user_passcode,
    get_admin_emails,
    get_allowed_domains,
    get_allowed_emails,
    get_env_allowed_emails,
    get_external_base_url,
    get_internal_bridge_secret,
    get_oauth_passcode,
    get_oauth_store,
    get_trusted_gateway_sa_email,
    hash_user_passcode,
    is_admin_email,
    is_email_allowed,
    is_oauth_mode,
    is_oidc_sso_configured,
    is_valid_email,
    verify_bearer_token,
    verify_session_cookie_value,
    verify_trusted_gateway_token,
)
from gpu_hunter_mcp.provisioner import sync_gcp_operation_status
from gpu_hunter_mcp.schemas import (
    AllowedUserInput,
    CalendarCheckRequest,
    DeclineRequestInput,
    HuntRequest,
    ProposeRequestInput,
)


def is_live_provisioning_enabled() -> bool:
    return os.getenv("ENABLE_LIVE_PROVISIONING", "false").strip().lower() == "true"


def _extract_client_bearer(headers: dict[str, str]) -> str:
    """
    Extracts the end-user Bearer token safely.
    When fronted by GCP API Gateway (TRUSTED_GATEWAY_SA_EMAIL set):
      - API Gateway puts its own IAM OIDC ID token in Authorization, and moves the
        original client Authorization header to X-Forwarded-Authorization.
      - We cryptographically verify the outer Authorization belongs to TRUSTED_GATEWAY_SA_EMAIL
        before trusting X-Forwarded-Authorization, and NEVER treat the gateway's own SA token
        as an end-user credential.
    """
    outer_auth = headers.get("authorization", "")
    outer_bearer = outer_auth.split(" ", 1)[1].strip() if outer_auth.lower().startswith("bearer ") else ""
    fwd_auth = headers.get("x-forwarded-authorization", "")
    fwd_bearer = fwd_auth.split(" ", 1)[1].strip() if fwd_auth.lower().startswith("bearer ") else ""

    trusted_gw = get_trusted_gateway_sa_email()
    if trusted_gw and outer_bearer and verify_trusted_gateway_token(outer_bearer):
        return fwd_bearer

    return outer_bearer


class MCPAuthAndPathMiddleware:
    """Pure ASGI middleware handling /mcp path normalization, OAuth 2.1 Bearer enforcement, and Web UI login."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        original_path = str(scope.get("path", ""))

        if (
            method == "OPTIONS"
            or original_path == "/healthz"
            or original_path in ("/login", "/logout")
            or original_path.startswith("/.well-known/")
            or original_path.startswith("/oauth/")
        ):
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }

        if original_path == "/mcp" or original_path.startswith("/mcp/"):
            if original_path == "/mcp":
                scope = dict(scope)
                scope["path"] = "/mcp/"

            client = scope.get("client")
            client_host = client[0] if client else ""
            bridge_token = headers.get("x-internal-bridge-token", "")
            is_internal_bridge = bool(
                client_host in ("127.0.0.1", "::1", "testclient")
                and bridge_token
                and hmac.compare_digest(bridge_token, get_internal_bridge_secret())
            )

            if is_internal_bridge:
                internal_source = headers.get("x-internal-call-source", "web_ui").strip().lower()
                if internal_source not in ("web_ui", "mcp_client"):
                    internal_source = "web_ui"
                src_token = CURRENT_CALL_SOURCE.set(internal_source)
                try:
                    await self.app(scope, receive, send)
                finally:
                    CURRENT_CALL_SOURCE.reset(src_token)
                return

            if not is_oauth_mode():
                src_token = CURRENT_CALL_SOURCE.set("mcp_client")
                try:
                    await self.app(scope, receive, send)
                finally:
                    CURRENT_CALL_SOURCE.reset(src_token)
                return

            bearer_token = _extract_client_bearer(headers)
            token_info = verify_bearer_token(bearer_token) if bearer_token else None
            if not token_info:
                base = get_external_base_url(scope)
                suffix = "/mcp/" if original_path.endswith("/") else "/mcp"
                www_auth = f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource{suffix}"'
                resp = JSONResponse(
                    status_code=401,
                    content={"error": "unauthorized", "error_description": "Valid Bearer token required."},
                    headers={"WWW-Authenticate": www_auth},
                )
                await resp(scope, receive, send)
                return

            scope = dict(scope)
            state = dict(scope.get("state") or {})
            state["authenticated_email"] = token_info["email"]
            scope["state"] = state
            ctx_token = CURRENT_AUTH_EMAIL.set(token_info["email"])
            src_token = CURRENT_CALL_SOURCE.set("mcp_client")
            try:
                await self.app(scope, receive, send)
            finally:
                CURRENT_CALL_SOURCE.reset(src_token)
                CURRENT_AUTH_EMAIL.reset(ctx_token)
            return

        if not is_oauth_mode():
            await self.app(scope, receive, send)
            return

        authenticated_email: str | None = None

        cookie_header = headers.get("cookie", "")
        if cookie_header:
            cookie = SimpleCookie()
            try:
                cookie.load(cookie_header)
                if SESSION_COOKIE_NAME in cookie:
                    authenticated_email = verify_session_cookie_value(cookie[SESSION_COOKIE_NAME].value)
            except Exception:
                authenticated_email = None

        if not authenticated_email:
            iap_header = headers.get("x-goog-authenticated-user-email", "")
            if iap_header:
                candidate = iap_header.split(":", 1)[-1].strip().lower()
                if is_email_allowed(candidate):
                    authenticated_email = candidate

        if not authenticated_email:
            bearer_token = _extract_client_bearer(headers)
            if bearer_token:
                token_info = verify_bearer_token(bearer_token)
                if token_info:
                    authenticated_email = token_info["email"]

        if authenticated_email:
            scope = dict(scope)
            state = dict(scope.get("state") or {})
            state["authenticated_email"] = authenticated_email
            scope["state"] = state
            await self.app(scope, receive, send)
            return

        if original_path.startswith("/api/"):
            resp = JSONResponse(
                status_code=401,
                content={"detail": "Authentication required. Please sign in at /login."},
            )
            await resp(scope, receive, send)
            return

        redirect_resp = RedirectResponse(url="/login", status_code=302)
        await redirect_resp(scope, receive, send)


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp.session_manager.run():
        yield


app = FastAPI(
    title="Capacity Hunter Web Dashboard + MCP Server",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(MCPAuthAndPathMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["WWW-Authenticate", "Mcp-Session-Id"],
)

app.include_router(create_oauth_router())

# Mount the FastMCP Streamable HTTP server directly at /mcp on the same Cloud Run port
app.mount("/mcp", mcp.streamable_http_app())

STATIC_DIR = Path(__file__).parent / "static"


@app.get("/", response_class=HTMLResponse)
async def serve_ui() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    return HTMLResponse(content=index_path.read_text(encoding="utf-8"))


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/me")
async def api_me(request: Request) -> dict[str, Any]:
    user_email = resolve_user_email(request)
    return {
        "email": user_email,
        "is_admin": is_admin_email(user_email),
        "default_project": os.getenv("GOOGLE_CLOUD_PROJECT", ""),
        "auth_mode": "oauth" if is_oauth_mode() else "iam",
        "sso_enabled": is_oidc_sso_configured(),
        "allow_chat_approval": is_chat_approval_allowed(),
        "live_provisioning_enabled": is_live_provisioning_enabled(),
        "access_profile": (
            "api_gateway"
            if get_trusted_gateway_sa_email()
            else ("direct_oauth" if is_oauth_mode() else "iam")
        ),
    }


def _require_admin(request: Request) -> str:
    caller = resolve_user_email(request)
    if not is_admin_email(caller):
        raise HTTPException(
            status_code=403,
            detail="Admin privileges required. Only the deployer/admin account can manage authorized users.",
        )
    return caller


def _build_allowed_users_payload() -> dict[str, Any]:
    env_emails = get_env_allowed_emails()
    admin_emails = get_admin_emails()
    cfg = get_oauth_store().get_allowed_users_config()
    added_emails = {str(e).strip().lower() for e in (cfg.get("added_emails") or []) if str(e).strip()}
    revoked_emails = {str(e).strip().lower() for e in (cfg.get("revoked_emails") or []) if str(e).strip()}
    user_passcodes = cfg.get("user_passcodes") or {}
    effective = sorted((env_emails - revoked_emails) | added_emails)

    users: list[dict[str, Any]] = []
    for email in effective:
        is_adm = email in admin_emails
        source = "Added in Dashboard" if email in added_emails and email not in env_emails else "Deploy Config"
        pw_entry = user_passcodes.get(email) if isinstance(user_passcodes, dict) else None
        has_personal = bool(isinstance(pw_entry, dict) and pw_entry.get("hash"))
        users.append({
            "email": email,
            "is_admin": is_adm,
            "removable": not is_adm,
            "source": source,
            "has_personal_code": has_personal,
            "passcode_updated_at": pw_entry.get("updated_at") if has_personal else None,
        })

    return {
        "users": users,
        "passcode_mode": bool(get_oauth_passcode()),
        "allowed_domains": sorted(get_allowed_domains()),
        "updated_at": cfg.get("updated_at"),
        "updated_by": cfg.get("updated_by"),
    }


@app.get("/api/admin/allowed-users")
async def api_list_allowed_users(request: Request) -> dict[str, Any]:
    _require_admin(request)
    try:
        return _build_allowed_users_payload()
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load authorized users: {format_exception_chain(exc)}") from exc


@app.post("/api/admin/allowed-users")
async def api_add_allowed_user(req: AllowedUserInput, request: Request) -> JSONResponse:
    caller = _require_admin(request)
    target = req.email.strip().lower()
    if not is_valid_email(target):
        raise HTTPException(status_code=400, detail=f"Invalid email address: '{req.email.strip()}'.")
    allowed_domains = get_allowed_domains()
    if allowed_domains:
        domain = target.rsplit("@", 1)[-1]
        if domain not in allowed_domains:
            raise HTTPException(
                status_code=400,
                detail=f"Domain '@{domain}' is blocked by OIDC_ALLOWED_DOMAINS ({', '.join(sorted(allowed_domains))}).",
            )
    try:
        raw_passcode: str | None = None
        pw_hash: str | None = None
        if get_oauth_passcode():
            raw_passcode = generate_user_passcode()
            pw_hash = hash_user_passcode(raw_passcode)
        get_oauth_store().add_allowed_email(target, actor_email=caller, passcode_hash=pw_hash)
        payload: dict[str, Any] = {"added": target, **_build_allowed_users_payload()}
        if raw_passcode:
            payload["generated_passcode"] = raw_passcode
        return JSONResponse(status_code=200, content=payload, headers={"Cache-Control": "no-store"})
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to add user: {format_exception_chain(exc)}") from exc


@app.post("/api/admin/allowed-users/rotate-code")
async def api_rotate_allowed_user_code(req: AllowedUserInput, request: Request) -> JSONResponse:
    caller = _require_admin(request)
    target = req.email.strip().lower()
    if not is_valid_email(target):
        raise HTTPException(status_code=400, detail=f"Invalid email address: '{req.email.strip()}'.")
    if not get_oauth_passcode():
        raise HTTPException(
            status_code=400,
            detail="Passcode sign-in is disabled on this server (Corporate SSO only).",
        )
    if target not in get_allowed_emails():
        raise HTTPException(status_code=404, detail=f"User '{target}' is not currently in the authorized users list.")
    try:
        raw_passcode = generate_user_passcode()
        pw_hash = hash_user_passcode(raw_passcode)
        get_oauth_store().set_user_passcode_hash(target, pw_hash, actor_email=caller)
        payload: dict[str, Any] = {
            "email": target,
            "generated_passcode": raw_passcode,
            **_build_allowed_users_payload(),
        }
        return JSONResponse(status_code=200, content=payload, headers={"Cache-Control": "no-store"})
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to rotate user access code: {format_exception_chain(exc)}") from exc


@app.post("/api/admin/allowed-users/remove")
async def api_remove_allowed_user(req: AllowedUserInput, request: Request) -> dict[str, Any]:
    caller = _require_admin(request)
    target = req.email.strip().lower()
    if not is_valid_email(target):
        raise HTTPException(status_code=400, detail=f"Invalid email address: '{req.email.strip()}'.")
    if is_admin_email(target):
        raise HTTPException(status_code=400, detail=f"Cannot remove the deployer/admin account '{target}'.")
    try:
        in_env = target in get_env_allowed_emails()
        get_oauth_store().remove_allowed_email(target, actor_email=caller, in_env=in_env)
        return {"removed": target, **_build_allowed_users_payload()}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to remove user: {format_exception_chain(exc)}") from exc


@app.post("/api/hunt")
async def api_hunt(req: HuntRequest) -> dict[str, Any]:
    try:
        result = await call_mcp_tool("hunt_gpu_capacity", req.model_dump())
        return {"result": result}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP hunt_gpu_capacity failed: {format_exception_chain(exc)}") from exc


@app.post("/api/calendar-check")
async def api_calendar_check(req: CalendarCheckRequest) -> dict[str, Any]:
    try:
        result = await call_mcp_tool("check_future_capacity", req.model_dump())
        return {"result": result}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP check_future_capacity failed: {format_exception_chain(exc)}") from exc


@app.get("/api/hunts")
async def api_list_hunts() -> dict[str, Any]:
    try:
        result = await call_mcp_tool("list_recent_hunts", {"limit": 15})
        return {"result": result}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP list_recent_hunts failed: {format_exception_chain(exc)}") from exc


@app.delete("/api/hunts/{hunt_id}")
async def api_delete_hunt(hunt_id: str) -> dict[str, Any]:
    try:
        deleted = get_firestore_store().delete_hunt(hunt_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Hunt '{hunt_id}' not found.")
        return {"hunt_id": hunt_id, "deleted": True}
    except HTTPException:
        raise
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to delete hunt: {format_exception_chain(exc)}") from exc


@app.get("/api/requests")
async def api_list_requests(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool("list_my_requests", {"owner_email": owner, "limit": 50})
        requests_list = result.get("requests", []) if isinstance(result, dict) else []
        return {
            "owner_email": owner,
            "requests": requests_list,
            "summary": summarize_requests(requests_list),
        }
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP list_my_requests failed: {format_exception_chain(exc)}") from exc


@app.post("/api/requests/cleanup")
async def api_cleanup_requests(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        deleted_count = get_firestore_store().cleanup_finished_requests(owner_email=owner)
        return {"owner_email": owner, "deleted_count": deleted_count}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Cleanup failed: {format_exception_chain(exc)}") from exc


@app.post("/api/proposals")
async def api_propose_request(req: ProposeRequestInput, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        args = {**req.model_dump(), "owner_email": owner}
        result = await call_mcp_tool("propose_gpu_provisioning", args)
        return {"result": result}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP propose_gpu_provisioning failed: {format_exception_chain(exc)}") from exc


@app.post("/api/requests/{request_id}/approve")
async def api_approve_request(request_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool("approve_gpu_request", {"request_id": request_id, "owner_email": owner})
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Approve failed: {msg}") from exc


@app.post("/api/requests/{request_id}/decline")
async def api_decline_request(
    request_id: str,
    request: Request,
    body: DeclineRequestInput | None = Body(default=None),
) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        args: dict[str, Any] = {"request_id": request_id, "owner_email": owner}
        if body and body.reason.strip():
            args["reason"] = body.reason.strip()
        result = await call_mcp_tool("decline_gpu_request", args)
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Decline failed: {msg}") from exc


@app.post("/api/requests/{request_id}/sync")
async def api_sync_request(request_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    store = get_firestore_store()
    try:
        doc = store.get_request(request_id=request_id, owner_email=owner)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not doc:
        raise HTTPException(status_code=404, detail=f"Request '{request_id}' not found.")

    sync_res = sync_gcp_operation_status(doc)
    if sync_res.get("updated"):
        extra: dict[str, Any] = {}
        if sync_res.get("error"):
            extra["error"] = sync_res["error"]
        if sync_res.get("operation_note"):
            extra["operation_note"] = sync_res["operation_note"]
        updated = store.update_request_status(
            request_id,
            sync_res["status"],
            extra=extra,
            actor=owner,
            note=sync_res.get("operation_note") or sync_res.get("error") or "Synced from GCP",
        )
        return {"updated": True, "request": updated, **sync_res}

    return {"updated": False, "request": doc, **sync_res}


@app.delete("/api/requests/{request_id}")
async def api_delete_request(request_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool("delete_gpu_request", {"request_id": request_id, "owner_email": owner})
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Delete failed: {msg}") from exc
