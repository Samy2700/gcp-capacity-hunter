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

from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, resolve_user_email
from gpu_hunter_mcp.mcp_client_bridge import call_mcp_tool, format_exception_chain, list_mcp_tools
from gpu_hunter_mcp.mcp_server import mcp
from gpu_hunter_mcp.oauth_provider import (
    SESSION_COOKIE_NAME,
    create_oauth_router,
    get_external_base_url,
    get_internal_bridge_secret,
    is_email_allowed,
    is_oauth_mode,
    verify_bearer_token,
    verify_session_cookie_value,
)
from gpu_hunter_mcp.schemas import ChatRequest, HuntRequest, ProposeRequestInput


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

            if is_internal_bridge or not is_oauth_mode():
                await self.app(scope, receive, send)
                return

            auth_header = headers.get("authorization", "")
            bearer_token = auth_header.split(" ", 1)[1].strip() if auth_header.lower().startswith("bearer ") else ""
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
            try:
                await self.app(scope, receive, send)
            finally:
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
            auth_header = headers.get("authorization", "")
            if auth_header.lower().startswith("bearer "):
                token_info = verify_bearer_token(auth_header.split(" ", 1)[1].strip())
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
    title="GPU Hunter Web UI + MCP Server (Approach B)",
    version="0.4.0",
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
async def api_me(request: Request) -> dict[str, str]:
    return {
        "email": resolve_user_email(request),
        "default_project": os.getenv("GOOGLE_CLOUD_PROJECT", ""),
        "auth_mode": "oauth" if is_oauth_mode() else "iam",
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
    owner = resolve_user_email(request)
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
    vertex_project = os.getenv("VERTEX_PROJECT_ID") or req.project_id
    claude_model = os.getenv("VERTEX_CLAUDE_MODEL", "claude-sonnet-4-6")

    client = AnthropicVertex(region=vertex_region, project_id=vertex_project)
    system_prompt = (
        "You are GPU Hunter for GCP, an expert Cloud GPU capacity assistant running inside the customer's GCP project. "
        f"The customer's default GCP project_id is '{req.project_id}', and the authenticated user's verified email is '{owner}'. "
        "Always use MCP tools to inspect real GCP quotas, zones, and stockout logs before answering. "
        "When the user asks to create or provision GPUs, ALWAYS use 'propose_gpu_provisioning' (with owner_email set to "
        f"'{owner}') so the request enters AWAITING_APPROVAL in Firestore and the user can explicitly Accept or Decline it in Tab 3. "
        "NEVER call 'approve_gpu_request' unless the user explicitly types 'approve <request_id>'."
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
                tool_out, call_trace = await call_mcp_tool(tu.name, tool_args)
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
