from datetime import datetime, timedelta, timezone
import json
import os
import time
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from gpu_hunter_mcp.oauth_provider import get_internal_bridge_secret


def get_mcp_url() -> str:
    port = os.getenv("PORT", "8000")
    return os.getenv("MCP_SERVER_URL", f"http://127.0.0.1:{port}/mcp")


def format_exception_chain(exc: BaseException) -> str:
    """Unwraps anyio/asyncio ExceptionGroup (TaskGroup) to surface the real root cause."""
    if isinstance(exc, BaseExceptionGroup):
        parts = [format_exception_chain(sub) for sub in exc.exceptions]
        return " | ".join(parts)
    return f"{type(exc).__name__}: {exc}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def _extract_tool_output(result: Any) -> tuple[Any, str | None]:
    texts = [c.text for c in getattr(result, "content", []) if getattr(c, "text", None)]
    joined = "\n".join(texts)
    if getattr(result, "isError", False):
        return None, (joined or "MCP tool returned an error")
    if getattr(result, "structuredContent", None) is not None:
        sc = result.structuredContent
        if isinstance(sc, dict) and list(sc.keys()) == ["result"] and isinstance(sc["result"], dict):
            return sc["result"], None
        return sc, None
    try:
        return json.loads(joined), None
    except Exception:
        return {"raw_text": joined}, None


async def list_mcp_tools(mcp_url: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Connects to the MCP server, initializes session, and lists available tools with trace."""
    url = mcp_url or get_mcp_url()
    trace: list[dict[str, Any]] = []
    headers = {"X-Internal-Bridge-Token": get_internal_bridge_secret()}

    async with streamablehttp_client(url, headers=headers, timeout=timedelta(seconds=60)) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            t0 = time.perf_counter()
            init_res = await session.initialize()
            trace.append({
                "timestamp": _now_iso(),
                "method": "initialize",
                "target": url,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "request": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "gpu-hunter-web-ui"}},
                "response": {
                    "serverName": init_res.serverInfo.name,
                    "serverVersion": init_res.serverInfo.version,
                },
            })

            t1 = time.perf_counter()
            tools_res = await session.list_tools()
            tools_list = [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "input_schema": t.inputSchema,
                }
                for t in tools_res.tools
            ]
            trace.append({
                "timestamp": _now_iso(),
                "method": "tools/list",
                "target": url,
                "latency_ms": round((time.perf_counter() - t1) * 1000, 1),
                "request": {},
                "response": {"tool_names": [t["name"] for t in tools_list]},
            })
            return tools_list, trace


async def call_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any],
    mcp_url: str | None = None,
    call_source: str = "web_ui",
) -> tuple[Any, list[dict[str, Any]]]:
    """Calls a single MCP tool over Streamable HTTP and returns (parsed_output, mcp_trace)."""
    url = mcp_url or get_mcp_url()
    trace: list[dict[str, Any]] = []
    parsed: Any = None
    tool_err: str | None = None
    headers = {
        "X-Internal-Bridge-Token": get_internal_bridge_secret(),
        "X-Internal-Call-Source": call_source,
    }

    async with streamablehttp_client(url, headers=headers, timeout=timedelta(seconds=110)) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            t0 = time.perf_counter()
            init_res = await session.initialize()
            trace.append({
                "timestamp": _now_iso(),
                "method": "initialize",
                "target": url,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "request": {"clientInfo": {"name": "gpu-hunter-web-ui"}},
                "response": {"serverName": init_res.serverInfo.name},
            })

            t1 = time.perf_counter()
            result = await session.call_tool(tool_name, arguments=arguments)
            parsed, tool_err = _extract_tool_output(result)
            trace.append({
                "timestamp": _now_iso(),
                "method": "tools/call",
                "tool": tool_name,
                "target": url,
                "latency_ms": round((time.perf_counter() - t1) * 1000, 1),
                "request": {"name": tool_name, "arguments": arguments},
                "response": {"error": tool_err} if tool_err else parsed,
            })

    # Raise AFTER exiting streamablehttp_client/ClientSession so anyio TaskGroup doesn't wrap it
    if tool_err is not None:
        raise RuntimeError(tool_err)

    return parsed, trace
