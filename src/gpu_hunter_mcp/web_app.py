from contextlib import asynccontextmanager
import hmac
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
from typing import Any

from anthropic import AnthropicVertex
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, CURRENT_CALL_SOURCE, resolve_user_email
from gpu_hunter_mcp.mcp_client_bridge import call_mcp_tool, format_exception_chain, list_mcp_tools
from gpu_hunter_mcp.mcp_server import is_chat_approval_allowed, mcp
from gpu_hunter_mcp.oauth_provider import (
    SESSION_COOKIE_NAME,
    create_oauth_router,
    get_external_base_url,
    get_internal_bridge_secret,
    get_trusted_gateway_sa_email,
    is_email_allowed,
    is_oauth_mode,
    is_oidc_sso_configured,
    verify_bearer_token,
    verify_session_cookie_value,
    verify_trusted_gateway_token,
)
from gpu_hunter_mcp.schemas import CalendarCheckRequest, ChatRequest, HuntRequest, ProposeRequestInput


def is_vertex_chat_enabled() -> bool:
    return os.getenv("ENABLE_VERTEX_CHAT", "false").strip().lower() == "true"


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
    title="Capacity Hunter Web UI + MCP Server",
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
    return {
        "email": resolve_user_email(request),
        "default_project": os.getenv("GOOGLE_CLOUD_PROJECT", ""),
        "auth_mode": "oauth" if is_oauth_mode() else "iam",
        "sso_enabled": is_oidc_sso_configured(),
        "vertex_chat_enabled": is_vertex_chat_enabled(),
        "allow_chat_approval": is_chat_approval_allowed(),
        "live_provisioning_enabled": is_live_provisioning_enabled(),
        "access_profile": (
            "api_gateway"
            if get_trusted_gateway_sa_email()
            else ("direct_oauth" if is_oauth_mode() else "iam")
        ),
    }


@app.get("/api/mcp/tools")
async def api_mcp_tools() -> dict[str, Any]:
    try:
        tools, trace = await list_mcp_tools()
        return {"tools": tools, "mcp_trace": trace}
    except BaseException as exc:
        raise HTTPException(status_code=502, detail=f"Failed to connect to MCP server: {format_exception_chain(exc)}") from exc


@app.post("/api/hunt")
async def api_hunt(req: HuntRequest) -> dict[str, Any]:
    try:
        result, trace = await call_mcp_tool("hunt_gpu_capacity", req.model_dump())
        return {"result": result, "mcp_trace": trace}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP hunt_gpu_capacity failed: {format_exception_chain(exc)}") from exc


@app.post("/api/calendar-check")
async def api_calendar_check(req: CalendarCheckRequest) -> dict[str, Any]:
    try:
        result, trace = await call_mcp_tool("check_future_capacity", req.model_dump())
        return {"result": result, "mcp_trace": trace}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP check_future_capacity failed: {format_exception_chain(exc)}") from exc


@app.get("/api/hunts")
async def api_list_hunts() -> dict[str, Any]:
    try:
        result, trace = await call_mcp_tool("list_recent_hunts", {"limit": 15})
        return {"result": result, "mcp_trace": trace}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP list_recent_hunts failed: {format_exception_chain(exc)}") from exc


@app.get("/api/requests")
async def api_list_requests(request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result, trace = await call_mcp_tool("list_my_requests", {"owner_email": owner, "limit": 25})
        return {"owner_email": owner, "requests": result.get("requests", []), "mcp_trace": trace}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP list_my_requests failed: {format_exception_chain(exc)}") from exc


@app.post("/api/proposals")
async def api_propose_request(req: ProposeRequestInput, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        args = {**req.model_dump(), "owner_email": owner}
        result, trace = await call_mcp_tool("propose_gpu_provisioning", args)
        return {"result": result, "mcp_trace": trace}
    except BaseException as exc:
        raise HTTPException(status_code=500, detail=f"MCP propose_gpu_provisioning failed: {format_exception_chain(exc)}") from exc


@app.post("/api/requests/{request_id}/approve")
async def api_approve_request(request_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result, trace = await call_mcp_tool("approve_gpu_request", {"request_id": request_id, "owner_email": owner})
        return {"result": result, "mcp_trace": trace}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Approve failed: {msg}") from exc


@app.post("/api/requests/{request_id}/decline")
async def api_decline_request(request_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result, trace = await call_mcp_tool("decline_gpu_request", {"request_id": request_id, "owner_email": owner})
        return {"result": result, "mcp_trace": trace}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Decline failed: {msg}") from exc


@app.delete("/api/requests/{request_id}")
async def api_delete_request(request_id: str, request: Request) -> dict[str, Any]:
    owner = resolve_user_email(request)
    try:
        result, trace = await call_mcp_tool("delete_gpu_request", {"request_id": request_id, "owner_email": owner})
        return {"result": result, "mcp_trace": trace}
    except BaseException as exc:
        msg = format_exception_chain(exc)
        code = 403 if "different user" in msg else 500
        raise HTTPException(status_code=code, detail=f"Delete failed: {msg}") from exc


@app.post("/api/chat")
async def api_chat(req: ChatRequest, request: Request) -> dict[str, Any]:
    if not is_vertex_chat_enabled():
        raise HTTPException(
            status_code=503,
            detail=(
                "In-app Vertex AI Chat is disabled by default so aiplatform.googleapis.com is not required. "
                "Use Claude or Gemini CLI via MCP, or redeploy with './deploy.sh --with-vertex-chat'."
            ),
        )

    owner = resolve_user_email(request)
    target_project = req.project_id.strip() or os.getenv("GOOGLE_CLOUD_PROJECT", "")
    all_trace: list[dict[str, Any]] = []
    try:
        mcp_tools, discovery_trace = await list_mcp_tools()
        all_trace.extend(discovery_trace)
    except BaseException as exc:
        raise HTTPException(status_code=502, detail=f"MCP discovery failed: {format_exception_chain(exc)}") from exc

    anthropic_tools = [
        {
            "name": t["name"],
            "description": t["description"],
            "input_schema": t["input_schema"],
        }
        for t in mcp_tools
    ]

    vertex_region = os.getenv("VERTEX_REGION", "global")
    vertex_project = os.getenv("VERTEX_PROJECT_ID") or target_project
    claude_model = os.getenv("VERTEX_CLAUDE_MODEL", "claude-sonnet-4-6")

    client = AnthropicVertex(region=vertex_region, project_id=vertex_project)
    system_prompt = (
        "You are Capacity Hunter for GCP, an expert Cloud GPU capacity assistant running inside the customer's GCP project. "
        f"The customer's default GCP project_id is '{target_project}', and the authenticated user's verified email is '{owner}'. "
        "Always use MCP tools to inspect real GCP quotas, zones, Spot Capacity Advisor scores, Calendar Mode availability, and stockout logs before answering. "
        "When the user asks to create or provision GPUs, ALWAYS use 'propose_gpu_provisioning' so the request enters "
        "AWAITING_APPROVAL in Firestore ($0 spent). NEVER call 'approve_gpu_request' unless the user explicitly confirms the "
        "machine type, zone, estimated hourly USD cost, and exact resource name."
    )

    messages: list[dict[str, Any]] = list(req.history) + [{"role": "user", "content": req.message}]

    try:
        for _ in range(5):
            response = client.messages.create(
                model=claude_model,
                max_tokens=2048,
                system=system_prompt,
                tools=anthropic_tools,
                messages=messages,
            )

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                text_parts = [b.text for b in response.content if b.type == "text"]
                return {
                    "reply": "\n".join(text_parts),
                    "model": claude_model,
                    "mcp_trace": all_trace,
                }

            assistant_blocks = []
            for b in response.content:
                if b.type == "text":
                    assistant_blocks.append({"type": "text", "text": b.text})
                elif b.type == "tool_use":
                    assistant_blocks.append({
                        "type": "tool_use",
                        "id": b.id,
                        "name": b.name,
                        "input": b.input,
                    })
            messages.append({"role": "assistant", "content": assistant_blocks})

            tool_results = []
            for tu in tool_uses:
                # Enforce server-side verified owner_email on all user-scoped tools
                tool_args = dict(tu.input)
                if tu.name in ("propose_gpu_provisioning", "list_my_requests", "approve_gpu_request", "decline_gpu_request", "delete_gpu_request"):
                    tool_args["owner_email"] = owner
                if tu.name == "approve_gpu_request" and not is_chat_approval_allowed():
                    tool_out = {
                        "approved": False,
                        "error": (
                            "Chat approval is disabled by organization policy (ALLOW_CHAT_APPROVAL=false). "
                            "Use Tab 3 (Approvals) to click Accept."
                        ),
                    }
                    call_trace = []
                else:
                    tool_out, call_trace = await call_mcp_tool(tu.name, tool_args, call_source="mcp_client")
                all_trace.extend(call_trace)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "content": json.dumps(tool_out),
                })

            messages.append({"role": "user", "content": tool_results})

        return {"reply": "Reached max tool iterations.", "model": claude_model, "mcp_trace": all_trace}
    except BaseException as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Claude on Vertex AI error ({claude_model} in {vertex_region}): {format_exception_chain(exc)}",
        ) from exc
