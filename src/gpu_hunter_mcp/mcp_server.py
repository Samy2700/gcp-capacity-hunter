import os
from typing import Literal, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL
from gpu_hunter_mcp.firestore_store import FirestoreStore
from gpu_hunter_mcp.gcp_collector import run_gpu_hunt
from gpu_hunter_mcp.provisioner import (
    build_provisioning_proposal,
    delete_gcp_resource,
    execute_gcp_provisioning,
)

mcp = FastMCP(
    "GCP-GPU-Hunter",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    # Cloud Run / proxy rewrites Host to *.run.app, so disable local-only DNS rebinding check
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

_store: FirestoreStore | None = None


def get_firestore_store() -> FirestoreStore:
    global _store
    if _store is None:
        _store = FirestoreStore()
    return _store


def _effective_owner(owner_email: str) -> str:
    verified = CURRENT_AUTH_EMAIL.get()
    if verified:
        return verified.strip().lower()
    return (owner_email or os.getenv("DEFAULT_USER_EMAIL", "you@company.com")).strip().lower()


@mcp.tool()
def hunt_gpu_capacity(
    project_id: str,
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY",
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
) -> dict:
    """
    Inspects GCP Compute Engine zones, regional On-Demand & Spot quotas, idle reservations,
    and Cloud Logging stockout events. Saves the hunt snapshot to Firestore and returns
    ranked options, CLI commands, Console deep-links, and GTM escalation JSON.
    """
    result = run_gpu_hunt(
        project_id=project_id,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        consumption_model=consumption_model,
        geo_constraint=geo_constraint,
        allow_fallback=allow_fallback,
        gcs_bucket_region=gcs_bucket_region,
    )
    try:
        hunt_id = get_firestore_store().save_hunt(result)
        result["firestore_hunt_id"] = hunt_id
    except Exception as exc:
        result["firestore_warning"] = f"Firestore save skipped: {exc}"
    return result


@mcp.tool()
def list_recent_hunts(limit: int = 10) -> dict:
    """Lists recent GPU capacity hunt snapshots saved in Cloud Firestore."""
    hunts = get_firestore_store().list_hunts(limit=limit)
    return {"count": len(hunts), "hunts": hunts}


@mcp.tool()
def propose_gpu_provisioning(
    project_id: str,
    zone: str,
    gpu_type: str,
    gpu_count: int = 1,
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"] = "DWS_FLEX_START",
    resource_kind: Literal["VM_INSTANCE", "RESERVATION"] = "VM_INSTANCE",
    owner_email: str = "",
) -> dict:
    """
    Creates a locked, AWAITING_APPROVAL provisioning proposal in Firestore assigned to owner_email.
    Spends $0 and creates NO GCP resources until the user explicitly approves it.
    """
    resolved_owner = _effective_owner(owner_email)
    proposal = build_provisioning_proposal(
        project_id=project_id,
        zone=zone,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        provisioning_model=provisioning_model,
        resource_kind=resource_kind,
        owner_email=resolved_owner,
    )
    return get_firestore_store().create_request(proposal)


@mcp.tool()
def list_my_requests(owner_email: str = "", limit: int = 25) -> dict:
    """Lists GPU provisioning proposals and provisioned resources belonging strictly to owner_email."""
    resolved_owner = _effective_owner(owner_email)
    reqs = get_firestore_store().list_requests(owner_email=resolved_owner, limit=limit)
    return {"owner_email": resolved_owner, "count": len(reqs), "requests": reqs}


@mcp.tool()
def approve_gpu_request(request_id: str, owner_email: str = "") -> dict:
    """
    Approves an AWAITING_APPROVAL request belonging to owner_email via Firestore transaction,
    executes the immutable Compute Engine VM or Reservation creation, and updates Firestore.
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    claimed = store.claim_for_provisioning(request_id=request_id, owner_email=resolved_owner)
    exec_res = execute_gcp_provisioning(claimed)
    if exec_res["ok"]:
        updated = store.update_request_status(
            request_id,
            "PROVISIONED",
            extra={
                "operation_name": exec_res["operation_name"],
                "gcp_resource_name": exec_res["gcp_resource_name"],
            },
        )
        return {"approved": True, "request": updated}
    updated = store.update_request_status(
        request_id,
        "FAILED",
        extra={"error": exec_res["error"]},
    )
    return {"approved": False, "error": exec_res["error"], "request": updated}


@mcp.tool()
def decline_gpu_request(request_id: str, owner_email: str = "") -> dict:
    """Declines an AWAITING_APPROVAL request belonging to owner_email ($0 spent)."""
    resolved_owner = _effective_owner(owner_email)
    updated = get_firestore_store().decline_request(request_id=request_id, owner_email=resolved_owner)
    return {"declined": True, "request": updated}


@mcp.tool()
def delete_gpu_request(request_id: str, owner_email: str = "") -> dict:
    """
    Deletes a request belonging to owner_email. If the request was PROVISIONED in GCP,
    deletes the live Compute Engine VM or Reservation FIRST to stop billing, then removes Firestore doc.
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    doc = store.get_request(request_id, owner_email=resolved_owner)
    if not doc:
        return {"request_id": request_id, "deleted": False, "error": "Request not found."}
    teardown = delete_gcp_resource(doc)
    store.delete_request(request_id, owner_email=resolved_owner)
    return {"request_id": request_id, "deleted": True, "gcp_teardown": teardown}


if __name__ == "__main__":
    transport = os.getenv("MCP_TRANSPORT", "streamable-http")
    mcp.run(transport=transport)
