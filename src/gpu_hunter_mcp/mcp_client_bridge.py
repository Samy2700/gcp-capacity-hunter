from datetime import timedelta
import json
import os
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


async def call_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any],
    mcp_url: str | None = None,
    call_source: str = "web_ui",
) -> Any:
    """Calls a single MCP tool over Streamable HTTP and returns the parsed output."""
    url = mcp_url or get_mcp_url()
    parsed: Any = None
    tool_err: str | None = None
    headers = {
        "X-Internal-Bridge-Token": get_internal_bridge_secret(),
        "X-Internal-Call-Source": call_source,
    }

    async with streamablehttp_client(url, headers=headers, timeout=timedelta(seconds=110)) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool(tool_name, arguments=arguments)
            parsed, tool_err = _extract_tool_output(result)

    # Raise AFTER exiting streamablehttp_client/ClientSession so anyio TaskGroup doesn't wrap it
    if tool_err is not None:
        raise RuntimeError(tool_err)

    return parsed
