from datetime import timedelta
import os
import subprocess
import time
from typing import Any, Literal, Optional

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.fastmcp import FastMCP

CLOUD_RUN_MCP_URL = os.getenv(
    "CLOUD_RUN_MCP_URL",
    "https://gpu-hunter-web-mcp-YOUR-HASH.europe-west1.run.app/mcp/",
)

_cached_token: str = ""
_token_expiry: float = 0.0


def _get_identity_token() -> str:
    """Fetches and caches a Bearer token (MCP_BEARER_TOKEN or gcloud IAM Identity Token)."""
    static_token = os.getenv("MCP_BEARER_TOKEN", "").strip()
    if static_token:
        return static_token

    global _cached_token, _token_expiry
    now = time.time()
    if _cached_token and now < _token_expiry:
        return _cached_token

    token = subprocess.check_output(
        ["gcloud", "auth", "print-identity-token"],
        text=True,
        timeout=15,
    ).strip()
    _cached_token = token
    # Refresh every 45 minutes (GCP identity tokens last 60 minutes)
    _token_expiry = now + 45 * 60
    return _cached_token


async def _forward_tool(tool_name: str, arguments: dict[str, Any]) -> Any:
    """Forwards an MCP tool call over HTTPS with IAM Bearer token to Cloud Run /mcp/."""
    token = _get_identity_token()
    headers = {"Authorization": f"Bearer {token}"}
    async with streamablehttp_client(
        CLOUD_RUN_MCP_URL,
        headers=headers,
        timeout=timedelta(seconds=110),
    ) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool(tool_name, arguments=arguments)
            if getattr(result, "structuredContent", None) is not None:
                sc = result.structuredContent
                if isinstance(sc, dict) and list(sc.keys()) == ["result"] and isinstance(sc["result"], dict):
                    return sc["result"]
                return sc
            texts = [c.text for c in getattr(result, "content", []) if getattr(c, "text", None)]
            return {"output": "\n".join(texts)}


desktop_mcp = FastMCP("Capacity-Hunter-Desktop")


@desktop_mcp.tool()
async def hunt_gpu_capacity(
    project_id: str = "",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY",
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
    include_capacity_advice: bool = True,
) -> dict:
    """Inspects GCP quotas, zones, idle reservations, stockout logs, and Spot Capacity Advisor via Cloud Run."""
    return await _forward_tool(
        "hunt_gpu_capacity",
        {
            "project_id": project_id,
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "consumption_model": consumption_model,
            "geo_constraint": geo_constraint,
            "allow_fallback": allow_fallback,
            "gcs_bucket_region": gcs_bucket_region,
            "include_capacity_advice": include_capacity_advice,
        },
    )


@desktop_mcp.tool()
async def check_future_capacity(
    project_id: str = "",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    region: Optional[str] = None,
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    min_duration_days: int = 1,
    max_duration_days: int = 7,
    start_window_days: int = 30,
) -> dict:
    """Probes GCP Compute Engine Calendar Mode (advice.calendarMode) for future GPU availability windows."""
    return await _forward_tool(
        "check_future_capacity",
        {
            "project_id": project_id,
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "region": region,
            "geo_constraint": geo_constraint,
            "min_duration_days": min_duration_days,
            "max_duration_days": max_duration_days,
            "start_window_days": start_window_days,
        },
    )


@desktop_mcp.tool()
async def list_recent_hunts(limit: int = 10) -> dict:
    """Lists recent GPU capacity hunt snapshots saved in Firestore."""
    return await _forward_tool("list_recent_hunts", {"limit": limit})


@desktop_mcp.tool()
async def propose_gpu_provisioning(
    zone: str,
    gpu_type: str,
    project_id: str = "",
    gpu_count: int = 1,
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"] = "DWS_FLEX_START",
    resource_kind: Literal["VM_INSTANCE", "RESERVATION"] = "VM_INSTANCE",
    owner_email: str = "",
) -> dict:
    """Creates an AWAITING_APPROVAL provisioning proposal in Firestore ($0 spent until accepted)."""
    return await _forward_tool(
        "propose_gpu_provisioning",
        {
            "project_id": project_id,
            "zone": zone,
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "provisioning_model": provisioning_model,
            "resource_kind": resource_kind,
            "owner_email": owner_email,
        },
    )


@desktop_mcp.tool()
async def list_my_requests(owner_email: str = "", limit: int = 25) -> dict:
    """Lists GPU provisioning proposals and provisioned resources belonging to the authenticated user."""
    return await _forward_tool("list_my_requests", {"owner_email": owner_email, "limit": limit})


@desktop_mcp.tool()
async def approve_gpu_request(
    request_id: str,
    confirm_resource_name: str = "",
    owner_email: str = "",
) -> dict:
    """Approves an AWAITING_APPROVAL request after explicit user confirmation of resource name and cost."""
    return await _forward_tool(
        "approve_gpu_request",
        {
            "request_id": request_id,
            "confirm_resource_name": confirm_resource_name,
            "owner_email": owner_email,
        },
    )


@desktop_mcp.tool()
async def decline_gpu_request(request_id: str, owner_email: str = "") -> dict:
    """Declines an AWAITING_APPROVAL request ($0 spent)."""
    return await _forward_tool("decline_gpu_request", {"request_id": request_id, "owner_email": owner_email})


@desktop_mcp.tool()
async def delete_gpu_request(request_id: str, owner_email: str = "") -> dict:
    """Deletes a request and tears down any live GCP VM or Reservation first."""
    return await _forward_tool("delete_gpu_request", {"request_id": request_id, "owner_email": owner_email})


def main() -> None:
    desktop_mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
