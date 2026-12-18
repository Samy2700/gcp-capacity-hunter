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
from gpu_hunter_mcp.background_worker import run_worker_tick
from gpu_hunter_mcp.firestore_store import summarize_missions, summarize_requests
from gpu_hunter_mcp.governance import get_user_role
from gpu_hunter_mcp.mcp_client_bridge import call_mcp_tool, format_exception_chain
from gpu_hunter_mcp.mcp_server import get_firestore_store, is_chat_approval_allowed, mcp
from gpu_hunter_mcp.notifier import (
    deliver_signed_custom_webhook,
    detect_and_validate_chat_webhook_url,
    get_email_config_status,
    get_notification_channels_status,
    resolve_google_chat_webhook,
    resolve_slack_webhook,
    resolve_teams_webhook,
    send_and_log_google_chat,
    send_and_log_slack,
    send_and_log_teams,
    validate_custom_webhook_url,
)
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
    get_trusted_scheduler_sa_email,
    hash_user_passcode,
    is_admin_email,
    is_email_allowed,
    is_oauth_mode,
    is_oidc_sso_configured,
    is_valid_email,
    verify_bearer_token,
    verify_session_cookie_value,
    verify_trusted_gateway_token,
    verify_trusted_scheduler_token,
)
from gpu_hunter_mcp.provisioner import sync_gcp_operation_status
from gpu_hunter_mcp.schemas import (
    AllowedUserInput,
    CalendarCheckRequest,
    DeclineRequestInput,
    GoogleChatWebhookInput,
    HuntRequest,
    ProposeRequestInput,
    StartBackgroundHuntInput,
    TestEmailInput,
    UpdateBackgroundHuntInput,
    UserRoleInput,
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
            or original_path.startswith("/internal/")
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
    title="Capacity Hunter Web Dashboard + Autonomous Background MCP Server",
    version="2.0.0",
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
        "role": get_user_role(user_email),
        "version": "2.0.0",
        "is_admin": is_admin_email(user_email),
        "default_project": os.getenv("GOOGLE_CLOUD_PROJECT", ""),
        "auth_mode": "oauth" if is_oauth_mode() else "iam",
        "sso_enabled": is_oidc_sso_configured(),
        "allow_chat_approval": is_chat_approval_allowed(),
        "live_provisioning_enabled": is_live_provisioning_enabled(),
        "background_agent_enabled": True,
        "email_notifications": get_email_config_status(),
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
            "role": get_user_role(email),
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


@app.post("/api/admin/allowed-users/role")
async def api_set_allowed_user_role(req: UserRoleInput, request: Request) -> dict[str, Any]:
    caller = _require_admin(request)
    target = req.email.strip().lower()
    if not is_valid_email(target):
        raise HTTPException(status_code=400, detail=f"Invalid email address: '{req.email.strip()}'.")
    if is_admin_email(target) and req.role != "ADMIN":
        raise HTTPException(status_code=400, detail=f"Cannot demote the primary deployer/admin account '{target}'.")
    try:
        get_oauth_store().set_user_role(target, req.role, actor_email=caller)
        return {"email": target, "role": req.role, **_build_allowed_users_payload()}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to update user role: {format_exception_chain(exc)}") from exc


@app.get("/api/governance/status")
async def api_governance_status(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool("get_enterprise_governance_status", {"owner_email": owner})
        return {"result": result}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load governance status: {format_exception_chain(exc)}") from exc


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


# ----------------------------------------------------------------------
# Internal Background Worker Tick (Cloud Scheduler OIDC IAM Only)
# ----------------------------------------------------------------------


@app.post("/internal/worker/tick")
async def internal_worker_tick(request: Request) -> dict[str, Any]:
    """
    Private endpoint invoked by GCP Cloud Scheduler every 5 minutes using an OIDC ID token
    minted by gpu-hunter-scheduler-sa. Never exposed via API Gateway.
    """
    trusted_scheduler = get_trusted_scheduler_sa_email()
    auth_header = request.headers.get("authorization", "")
    bearer = auth_header.split(" ", 1)[1].strip() if auth_header.lower().startswith("bearer ") else ""

    if trusted_scheduler:
        if not bearer or not verify_trusted_scheduler_token(bearer):
            raise HTTPException(
                status_code=403,
                detail="Forbidden: valid Cloud Scheduler OIDC token required.",
            )
    elif is_oauth_mode():
        # Refuse unauthenticated calls in public OAuth mode if scheduler SA is not configured
        client_host = request.client.host if request.client else ""
        bridge = request.headers.get("x-internal-bridge-token", "")
        if not (
            client_host in ("127.0.0.1", "::1", "testclient")
            and bridge
            and hmac.compare_digest(bridge, get_internal_bridge_secret())
        ):
            raise HTTPException(
                status_code=403,
                detail="Forbidden: TRUSTED_SCHEDULER_SA_EMAIL is not configured.",
            )

    try:
        return run_worker_tick(get_firestore_store())
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Worker tick failed: {format_exception_chain(exc)}") from exc


# ----------------------------------------------------------------------
# Background Hunt Missions & Email Alerts API (v2)
# ----------------------------------------------------------------------


@app.get("/api/missions")
async def api_list_missions(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        store = get_firestore_store()
        missions = store.list_missions(owner_email=owner, limit=50)
        alerts = store.list_notification_logs(owner_email=owner, limit=30)
        return {
            "owner_email": owner,
            "missions": missions,
            "summary": summarize_missions(missions),
            "alerts": alerts,
            "unread_alerts_count": sum(1 for a in alerts if not a.get("read")),
            "notification_channels": get_notification_channels_status(store, owner),
            "email_notifications": get_email_config_status(),
        }
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to list background hunts: {format_exception_chain(exc)}") from exc


@app.post("/api/missions")
async def api_start_mission(req: StartBackgroundHuntInput, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        args = {**req.model_dump(), "owner_email": owner}
        result = await call_mcp_tool("start_background_hunt", args)
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 400 if ("Unsupported" in msg or "requires" in msg or "must be" in msg) else 500
        raise HTTPException(status_code=code, detail=f"Failed to start background hunt: {msg}") from exc


@app.get("/api/missions/{mission_id}")
async def api_get_mission_details(mission_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool("get_background_hunt_details", {"mission_id": mission_id, "owner_email": owner})
        if isinstance(result, dict) and result.get("found") is False:
            raise HTTPException(status_code=404, detail=result.get("error", "Mission not found."))
        return {"result": result}
    except HTTPException:
        raise
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Failed to load mission details: {msg}") from exc


@app.post("/api/missions/{mission_id}/action")
async def api_update_mission(
    mission_id: str,
    body: UpdateBackgroundHuntInput,
    request: Request,
) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool(
            "update_background_hunt",
            {"mission_id": mission_id, "action": body.action, "owner_email": owner},
        )
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Mission update failed: {msg}") from exc


@app.post("/api/missions/{mission_id}/run-now")
async def api_run_mission_now(mission_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool("run_background_hunt_now", {"mission_id": mission_id, "owner_email": owner})
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else (404 if "not found" in msg.lower() else 500)
        raise HTTPException(status_code=code, detail=f"Immediate mission probe failed: {msg}") from exc


@app.post("/api/missions/{mission_id}/ai-advise")
async def api_ai_advise_mission(mission_id: str, request: Request) -> dict[str, Any]:
    """On-demand Vertex AI Gemini pivot diagnosis for a background hunt mission."""
    owner = resolve_user_email(request)
    notify_channels = False
    try:
        body = await request.json()
        if isinstance(body, dict):
            notify_channels = bool(body.get("notify_channels", False))
    except Exception:
        pass
    try:
        result = await call_mcp_tool(
            "analyze_mission_with_ai",
            {"mission_id": mission_id, "notify_channels": notify_channels, "owner_email": owner},
        )
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else (404 if "not found" in msg.lower() else 500)
        raise HTTPException(status_code=code, detail=f"AI mission analysis failed: {msg}") from exc


@app.delete("/api/missions/{mission_id}")
async def api_delete_mission(mission_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        deleted = get_firestore_store().delete_mission(mission_id=mission_id, owner_email=owner)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Mission '{mission_id}' not found.")
        return {"mission_id": mission_id, "deleted": True}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except HTTPException:
        raise
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Delete mission failed: {format_exception_chain(exc)}") from exc


@app.get("/api/alerts")
async def api_list_alerts(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result = await call_mcp_tool("list_my_alerts", {"owner_email": owner, "limit": 50})
        return {"result": result}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load alerts: {format_exception_chain(exc)}") from exc


@app.post("/api/alerts/mark-read")
async def api_mark_alerts_read(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        marked = get_firestore_store().mark_notifications_read(owner_email=owner)
        return {"owner_email": owner, "marked_read": marked}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to mark alerts read: {format_exception_chain(exc)}") from exc


@app.post("/api/alerts/test-email")
async def api_test_email(request: Request, body: TestEmailInput | None = Body(default=None)) -> dict[str, Any]:
    owner = resolve_user_email(request)
    target = (body.to_email.strip() if body and body.to_email else "") or owner
    try:
        result = await call_mcp_tool("send_test_email_alert", {"to_email": target, "owner_email": owner})
        return {"result": result}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Test email failed: {format_exception_chain(exc)}") from exc


@app.get("/api/notifications/settings")
async def api_get_notification_settings(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        store = get_firestore_store()
        return {
            "owner_email": owner,
            "notification_channels": get_notification_channels_status(store, owner),
        }
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load notification settings: {format_exception_chain(exc)}") from exc


@app.post("/api/notifications/google-chat")
async def api_configure_chat_webhook(req: GoogleChatWebhookInput, request: Request) -> dict[str, Any]:
    """Saves or disconnects Slack, Google Chat, Microsoft Teams, or HMAC-signed Custom Webhooks."""
    owner = resolve_user_email(request)
    raw_url = (req.webhook_url or "").strip()
    channel = (req.channel or "auto").lower()

    if not raw_url:
        store = get_firestore_store()
        if channel == "slack":
            store.save_user_notification_settings(owner, slack_webhook_url="")
        elif channel == "google_chat":
            store.save_user_notification_settings(owner, google_chat_webhook_url="")
        elif channel == "teams":
            store.save_user_notification_settings(owner, teams_webhook_url="")
        elif channel == "custom_webhook":
            store.save_user_notification_settings(owner, custom_webhook_url="", custom_webhook_secret="")
        else:
            store.save_user_notification_settings(
                owner,
                slack_webhook_url="",
                google_chat_webhook_url="",
                teams_webhook_url="",
                custom_webhook_url="",
                custom_webhook_secret="",
            )
        return {
            "result": {
                "configured": False,
                "disconnected": True,
                "channel": channel,
                "notification_channels": get_notification_channels_status(store, owner),
            }
        }

    if channel == "custom_webhook":
        try:
            clean_url = validate_custom_webhook_url(raw_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        store = get_firestore_store()
        secret = (req.webhook_secret or "").strip()
        store.save_user_notification_settings(
            owner,
            custom_webhook_url=clean_url,
            custom_webhook_secret=secret,
        )
        test_res = None
        if req.send_test:
            test_res = deliver_signed_custom_webhook(
                webhook_url=clean_url,
                hmac_secret=secret,
                event_type="TEST",
                headline="Capacity Hunter HMAC-SHA256 Webhook Connected",
                summary="Test event from Capacity Hunter enterprise automation webhook.",
                facts=[("Account", owner), ("Signed", "Yes (HMAC-SHA256)" if secret else "No")],
                next_steps=["Verify X-Capacity-Hunter-Signature header on your receiver."],
            )
        return {
            "result": {
                "configured": True,
                "channel": "custom_webhook",
                "notification_channels": get_notification_channels_status(store, owner),
                "test_delivery": test_res,
            }
        }

    try:
        detected, _ = detect_and_validate_chat_webhook_url(raw_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    tool_name = {
        "slack": "configure_slack_notifications",
        "google_chat": "configure_google_chat_notifications",
        "teams": "configure_teams_notifications",
    }[detected]
    try:
        result = await call_mcp_tool(
            tool_name,
            {"webhook_url": raw_url, "send_test": req.send_test, "owner_email": owner},
        )
        return {"result": result}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 400 if "webhook URL" in msg else 500
        raise HTTPException(status_code=code, detail=msg) from exc


@app.post("/api/alerts/test-google-chat")
async def api_test_chat_bot(request: Request) -> dict[str, Any]:
    """Sends a test bot card to whichever chat channel(s) are connected (Slack, Google Chat, and/or MS Teams)."""
    owner = resolve_user_email(request)
    store = get_firestore_store()
    slack_url, _ = resolve_slack_webhook(store, owner)
    gchat_url, _ = resolve_google_chat_webhook(store, owner)
    teams_url, _ = resolve_teams_webhook(store, owner)
    if not slack_url and not gchat_url and not teams_url:
        raise HTTPException(
            status_code=400,
            detail="No Slack, Google Chat, or Microsoft Teams webhook is connected yet. Paste a webhook URL first.",
        )

    deliveries: list[dict[str, Any]] = []
    try:
        if slack_url:
            deliveries.append(
                send_and_log_slack(
                    store=store,
                    owner_email=owner,
                    webhook_url=slack_url,
                    event_type="TEST",
                    headline="Test Alert from Capacity Hunter Bot",
                    summary="If you can read this in Slack, your autonomous 7-day GPU hunting bot notifications are working!",
                    facts=[
                        ("Account", owner),
                        ("Channel", "Slack Bot"),
                        ("Scheduler", "Checks every 5 minutes in the background"),
                    ],
                    next_steps=[
                        "Start a 7-day background hunt in Tab 3 (Background Hunts) or ask Claude.",
                    ],
                )
            )
        if gchat_url:
            deliveries.append(
                send_and_log_google_chat(
                    store=store,
                    owner_email=owner,
                    webhook_url=gchat_url,
                    event_type="TEST",
                    headline="Test Alert from Capacity Hunter Bot",
                    summary="If you can read this in Google Chat, your autonomous GPU hunting bot notifications are working!",
                    facts=[
                        ("Account", owner),
                        ("Channel", "Google Chat Bot"),
                        ("Scheduler", "Checks every 5 minutes in the background"),
                    ],
                    next_steps=[
                        "Start a 7-day background hunt in Tab 3 (Background Hunts) or ask Claude.",
                    ],
                )
            )
        if teams_url:
            deliveries.append(
                send_and_log_teams(
                    store=store,
                    owner_email=owner,
                    webhook_url=teams_url,
                    event_type="TEST",
                    headline="Test Alert from Capacity Hunter Bot",
                    summary="If you can read this in Microsoft Teams, your autonomous GPU/TPU hunting bot is working!",
                    facts=[
                        ("Account", owner),
                        ("Channel", "Microsoft Teams Adaptive Card"),
                        ("Scheduler", "Checks every 5 minutes in the background"),
                    ],
                    next_steps=[
                        "Start a 7-day background hunt in Antigravity, Claude, or the Web Dashboard.",
                    ],
                )
            )
        primary = deliveries[0]
        return {
            "result": {
                "ok": all(d.get("ok") for d in deliveries),
                "status": primary["status"],
                "provider": primary["provider"],
                "error": "; ".join(d["error"] for d in deliveries if d.get("error")),
                "deliveries": deliveries,
            }
        }
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"Chat bot test failed: {format_exception_chain(exc)}") from exc
