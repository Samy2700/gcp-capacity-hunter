import os
from typing import Literal, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, CURRENT_CALL_SOURCE
from gpu_hunter_mcp.firestore_store import FirestoreStore
from gpu_hunter_mcp.gcp_collector import run_calendar_mode_check, run_gpu_hunt
from gpu_hunter_mcp.provisioner import (
    build_provisioning_proposal,
    delete_gcp_resource,
    execute_gcp_provisioning,
)

mcp = FastMCP(
    "Capacity-Hunter",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    # Cloud Run / API Gateway rewrites Host to *.run.app, so disable local-only DNS rebinding check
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


def _resolve_project_id(project_id: str) -> str:
    resolved = (project_id or os.getenv("GOOGLE_CLOUD_PROJECT", "")).strip()
    if not resolved:
        raise ValueError("project_id is required (set project_id or configure GOOGLE_CLOUD_PROJECT).")
    return resolved


def is_chat_approval_allowed() -> bool:
    return os.getenv("ALLOW_CHAT_APPROVAL", "true").strip().lower() != "false"


@mcp.tool()
def hunt_gpu_capacity(
    project_id: str = "",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY",
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
    include_capacity_advice: bool = True,
) -> dict:
    """
    Inspects GCP Compute Engine zones, regional On-Demand & Spot quotas, idle reservations,
    48-hour Cloud Logging stockout events, and live GCP Spot Capacity Advisor scores.
    Leave project_id empty to automatically use the deployed GCP project.
    Supported gpu_type values: nvidia-b200, nvidia-h200-141gb, nvidia-h100-mega-80gb,
    nvidia-h100-80gb, nvidia-a100-80gb, nvidia-tesla-a100, nvidia-l4, nvidia-tesla-t4.
    """
    resolved_project = _resolve_project_id(project_id)
    result = run_gpu_hunt(
        project_id=resolved_project,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        consumption_model=consumption_model,
        geo_constraint=geo_constraint,
        allow_fallback=allow_fallback,
        gcs_bucket_region=gcs_bucket_region,
        include_capacity_advice=include_capacity_advice,
    )
    try:
        hunt_id = get_firestore_store().save_hunt(result)
        result["firestore_hunt_id"] = hunt_id
    except Exception as exc:
        result["firestore_warning"] = f"Firestore save skipped: {exc}"
    return result


@mcp.tool()
def check_future_capacity(
    project_id: str = "",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    region: Optional[str] = None,
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    min_duration_days: int = 1,
    max_duration_days: int = 7,
    start_window_days: int = 30,
) -> dict:
    """
    Probes GCP Compute Engine Calendar Mode (advice.calendarMode) for future GPU reservation
    availability windows (1-90 days) across B200, H200, H100 Mega, and H100 machine types.
    Leave project_id empty to automatically use the deployed GCP project.
    """
    resolved_project = _resolve_project_id(project_id)
    return run_calendar_mode_check(
        project_id=resolved_project,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        region=region,
        geo_constraint=geo_constraint,
        min_duration_days=min_duration_days,
        max_duration_days=max_duration_days,
        start_window_days=start_window_days,
    )


@mcp.tool()
def list_recent_hunts(limit: int = 10) -> dict:
    """Lists recent GPU capacity hunt snapshots saved in Cloud Firestore."""
    hunts = get_firestore_store().list_hunts(limit=limit)
    return {"count": len(hunts), "hunts": hunts}


@mcp.tool()
def propose_gpu_provisioning(
    zone: str,
    gpu_type: str,
    project_id: str = "",
    gpu_count: int = 1,
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"] = "DWS_FLEX_START",
    resource_kind: Literal["VM_INSTANCE", "RESERVATION"] = "VM_INSTANCE",
    owner_email: str = "",
) -> dict:
    """
    Creates a locked, AWAITING_APPROVAL provisioning proposal in Firestore assigned to the
    authenticated user. Spends $0 and creates NO GCP resources until explicitly approved.
    Leave project_id empty to automatically use the deployed GCP project.
    """
    resolved_project = _resolve_project_id(project_id)
    resolved_owner = _effective_owner(owner_email)
    proposal = build_provisioning_proposal(
        project_id=resolved_project,
        zone=zone,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        provisioning_model=provisioning_model,
        resource_kind=resource_kind,
        owner_email=resolved_owner,
    )
    created = get_firestore_store().create_request(proposal)
    created["approval_guidance"] = (
        "Approve via Web Dashboard Tab 1 (My Proposals & Approvals -> Accept) or ask the user to explicitly confirm the cost, "
        f"then call approve_gpu_request(request_id='{created['request_id']}', "
        f"confirm_resource_name='{created['gcp_resource_name']}')."
        if is_chat_approval_allowed()
        else "Chat approval is locked by organization policy. Approve in the Capacity Hunter Web Dashboard -> Tab 1 (My Proposals & Approvals)."
    )
    return created


@mcp.tool()
def list_my_requests(owner_email: str = "", limit: int = 25) -> dict:
    """Lists GPU provisioning proposals and provisioned resources belonging strictly to the authenticated user."""
    resolved_owner = _effective_owner(owner_email)
    reqs = get_firestore_store().list_requests(owner_email=resolved_owner, limit=limit)
    return {"owner_email": resolved_owner, "count": len(reqs), "requests": reqs}


@mcp.tool()
def approve_gpu_request(
    request_id: str,
    confirm_resource_name: str = "",
    owner_email: str = "",
) -> dict:
    """
    Approves an AWAITING_APPROVAL request belonging to the authenticated user via Firestore transaction,
    waits for GCP Compute Engine operation completion, and records PROVISIONED, PROVISIONING, or FAILED.
    When called from AI chat (outside the Web Dashboard), you MUST first show the user the machine_type,
    zone, and estimated hourly USD cost, get explicit confirmation, and pass confirm_resource_name matching
    the proposal's gcp_resource_name.
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    call_source = CURRENT_CALL_SOURCE.get()

    if call_source != "web_ui":
        if not is_chat_approval_allowed():
            return {
                "approved": False,
                "error": (
                    "Chat approval is disabled by organization policy (ALLOW_CHAT_APPROVAL=false). "
                    "Open the Capacity Hunter Web Dashboard -> Tab 1 (My Proposals & Approvals) to click Accept."
                ),
            }
        doc = store.get_request(request_id=request_id, owner_email=resolved_owner)
        if not doc:
            return {"approved": False, "error": f"Request '{request_id}' not found."}
        if doc.get("status") != "AWAITING_APPROVAL":
            return {
                "approved": False,
                "error": f"Request '{request_id}' cannot be approved from status '{doc.get('status')}'.",
            }
        expected_name = str(doc.get("gcp_resource_name") or "")
        if confirm_resource_name.strip() != expected_name:
            return {
                "approved": False,
                "confirmation_required": True,
                "request_id": request_id,
                "expected_resource_name": expected_name,
                "resource_kind": doc.get("resource_kind"),
                "machine_type": doc.get("machine_type"),
                "vm_count": doc.get("vm_count", 1),
                "gpu_count": doc.get("gpu_count"),
                "zone": doc.get("zone"),
                "provisioning_model": doc.get("provisioning_model"),
                "est_hourly_usd": doc.get("est_hourly_usd"),
                "instruction": (
                    f"Show the user this billable summary ({doc.get('resource_kind')}: {doc.get('vm_count', 1)}x "
                    f"{doc.get('machine_type')} / {doc.get('gpu_count')}x {doc.get('gpu_type')} in {doc.get('zone')}, "
                    f"~${doc.get('est_hourly_usd')}/hr). After explicit user confirmation, re-call approve_gpu_request "
                    f"with confirm_resource_name='{expected_name}'."
                ),
            }

    claimed = store.claim_for_provisioning(request_id=request_id, owner_email=resolved_owner)
    exec_res = execute_gcp_provisioning(claimed)
    if exec_res["ok"]:
        final_status = exec_res.get("status", "PROVISIONED")
        extra: dict = {
            "operation_name": exec_res["operation_name"],
            "gcp_resource_name": exec_res["gcp_resource_name"],
            "approval_source": call_source,
            "approved_by": resolved_owner,
        }
        if exec_res.get("message"):
            extra["operation_note"] = exec_res["message"]
        updated = store.update_request_status(request_id, final_status, extra=extra)
        return {
            "approved": True,
            "pending": bool(exec_res.get("pending", False)),
            "status": final_status,
            "request": updated,
        }
    updated = store.update_request_status(
        request_id,
        "FAILED",
        extra={"error": exec_res["error"], "approval_source": call_source, "approved_by": resolved_owner},
    )
    return {"approved": False, "status": "FAILED", "error": exec_res["error"], "request": updated}


@mcp.tool()
def decline_gpu_request(request_id: str, reason: str = "", owner_email: str = "") -> dict:
    """Declines an AWAITING_APPROVAL request belonging to the authenticated user ($0 spent)."""
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    if reason.strip():
        updated = store.decline_request(request_id=request_id, owner_email=resolved_owner, reason=reason.strip())
    else:
        updated = store.decline_request(request_id=request_id, owner_email=resolved_owner)
    return {"declined": True, "request": updated}


@mcp.tool()
def delete_gpu_request(request_id: str, owner_email: str = "") -> dict:
    """
    Deletes a request belonging to the authenticated user. If the request was PROVISIONED or PROVISIONING
    in GCP, deletes the live Compute Engine VM or Reservation FIRST to stop billing, then removes Firestore.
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
