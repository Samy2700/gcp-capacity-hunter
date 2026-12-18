import os
from typing import Literal, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, CURRENT_CALL_SOURCE
from gpu_hunter_mcp.background_worker import (
    analyze_mission_with_ai as _analyze_mission_with_ai,
    run_worker_tick,
    validate_mission_spec,
)
from gpu_hunter_mcp.firestore_store import FirestoreStore, summarize_missions
from gpu_hunter_mcp.gcp_collector import (
    get_configured_target_projects,
    run_calendar_mode_check,
    run_gpu_hunt,
    run_multi_project_hunt,
)
from gpu_hunter_mcp.governance import (
    check_approval_guardrails,
    check_propose_allowed,
    compute_org_active_hourly_burn,
    get_org_max_hourly_usd,
    get_peer_approval_threshold_usd,
    get_provisioning_profile,
    get_user_role,
)
from gpu_hunter_mcp.local_mcp import (
    diagnose_capacity_blockers as _diagnose_capacity_blockers,
    recommend_gpu_architecture as _recommend_gpu_architecture,
)
from gpu_hunter_mcp.mcp_apps import (
    MCP_APP_MIME_TYPE,
    MISSIONS_APP_URI,
    MISSIONS_PANE_TOOL_META,
    MISSIONS_TOOL_META,
    RESOURCE_META,
    SCORECARD_APP_URI,
    SCORECARD_TOOL_META,
    build_missions_app_html,
    build_scorecard_app_html,
)
from gpu_hunter_mcp.notifier import (
    detect_and_validate_chat_webhook_url,
    get_email_config_status,
    get_notification_channels_status,
    resolve_google_chat_webhook,
    resolve_slack_webhook,
    send_and_log_email,
    send_and_log_google_chat,
    send_and_log_slack,
    send_and_log_teams,
    validate_google_chat_webhook_url,
    validate_slack_webhook_url,
    validate_teams_webhook_url,
)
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


@mcp.resource(
    SCORECARD_APP_URI,
    name="Capacity Hunter Scorecard",
    mime_type=MCP_APP_MIME_TYPE,
    meta=RESOURCE_META,
)
def scorecard_app_resource() -> str:
    return build_scorecard_app_html()


@mcp.resource(
    MISSIONS_APP_URI,
    name="Capacity Hunter Missions & Proposals",
    mime_type=MCP_APP_MIME_TYPE,
    meta=RESOURCE_META,
)
def missions_app_resource() -> str:
    return build_missions_app_html()


@mcp.tool(meta=SCORECARD_TOOL_META)
def hunt_gpu_capacity(
    project_id: str = "",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY",
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
    include_capacity_advice: bool = True,
    project_ids: Optional[list[str]] = None,
) -> dict:
    """
    Inspects GCP Compute Engine / Cloud TPU zones, regional quotas, live TPU Cloud Quotas, idle & shared
    reservations, 48-hour Cloud Logging stockout events, Spot Capacity Advisor scores, and live Cloud Billing
    SKU pricing (Accelerator + vCPU + RAM + 1yr/3yr CUD). Pass project_ids=['proj-a','proj-b'] or ['ALL']
    to probe multiple projects in parallel. Leave project_id empty to automatically use the deployed GCP project.
    Supported gpu_type values:
      GPUs: nvidia-b200, nvidia-h200-141gb, nvidia-h100-mega-80gb, nvidia-h100-80gb,
            nvidia-a100-80gb, nvidia-tesla-a100, nvidia-l4, nvidia-tesla-t4.
      Cloud TPUs: tpu-v6e-trillium, tpu-v5e, tpu-v5p.
      Large CPU/Memory: c4-highmem-96, c3-highcpu-176, m3-ultramem-128, m3-megamem-64, n4-highmem-80.
    """
    resolved_project = _resolve_project_id(project_id)
    raw_pids = [str(p).strip() for p in (project_ids or []) if str(p).strip()]
    if any(p.upper() == "ALL" for p in raw_pids):
        target_projects = get_configured_target_projects(resolved_project)
    elif raw_pids:
        target_projects = raw_pids
    else:
        target_projects = [resolved_project]

    if len(target_projects) > 1:
        result = run_multi_project_hunt(
            project_ids=target_projects,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            consumption_model=consumption_model,
            geo_constraint=geo_constraint,
            allow_fallback=allow_fallback,
            gcs_bucket_region=gcs_bucket_region,
            include_capacity_advice=include_capacity_advice,
        )
    else:
        result = run_gpu_hunt(
            project_id=target_projects[0],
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


@mcp.tool(meta=SCORECARD_TOOL_META)
def recommend_gpu_architecture(
    workload_type: Literal["inference", "lora", "qlora", "fine_tuning", "full_training", "cpu_memory", "analytics", "sap", "ray_head"] = "inference",
    model_params_b: float = 70.0,
    precision: Literal["bf16", "fp16", "fp8", "int8", "int4", "fp32"] = "bf16",
    max_hourly_usd: Optional[float] = None,
    duration_hours: int = 24,
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    sla_priority: Literal["cost", "balanced", "production"] = "balanced",
    include_tpus: bool = True,
    min_ram_gb: Optional[int] = None,
) -> dict:
    """
    Principal GCP AI & Compute sizing advisor across NVIDIA GPUs, Cloud TPUs (v6e Trillium, v5e, v5p),
    and Large CPU/Memory VMs (C4, C3, M3, N4) with full Accelerator + vCPU + RAM hourly SKU pricing.
    """
    return _recommend_gpu_architecture(
        workload_type=workload_type,
        model_params_b=model_params_b,
        precision=precision,
        max_hourly_usd=max_hourly_usd,
        duration_hours=duration_hours,
        geo_constraint=geo_constraint,
        sla_priority=sla_priority,
        include_tpus=include_tpus,
        min_ram_gb=min_ram_gb,
    )


@mcp.tool(meta=SCORECARD_TOOL_META)
def diagnose_capacity_blockers(
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    project_id: str = "",
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    error_message: str = "",
    quota_od_free: Optional[float] = None,
    quota_spot_free: Optional[float] = None,
) -> dict:
    """
    Diagnoses GPU/TPU/CPU quota=0 vs ZONE_RESOURCE_POOL_EXHAUSTED stockouts and returns exact GCP
    quota metrics, Console quota-increase deep-links, fallback families, and recovery options.
    """
    resolved_project = (project_id or os.getenv("GOOGLE_CLOUD_PROJECT", "")).strip()
    return _diagnose_capacity_blockers(
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        project_id=resolved_project,
        geo_constraint=geo_constraint,
        error_message=error_message,
        quota_od_free=quota_od_free,
        quota_spot_free=quota_spot_free,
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
    resource_kind: Literal["VM_INSTANCE", "RESERVATION", "TPU_QUEUED_RESOURCE", "GKE_NODE_POOL", "FUTURE_RESERVATION"] = "VM_INSTANCE",
    cluster_name: str = "ai-cluster",
    owner_email: str = "",
) -> dict:
    """
    Creates a locked, AWAITING_APPROVAL provisioning proposal in Firestore assigned to the
    authenticated user. Spends $0 and creates NO GCP resources until explicitly approved.
    Leave project_id empty to automatically use the deployed GCP project.
    """
    resolved_project = _resolve_project_id(project_id)
    resolved_owner = _effective_owner(owner_email)
    ok_prop, role_or_err = check_propose_allowed(resolved_owner)
    if not ok_prop:
        raise PermissionError(role_or_err)
    proposal = build_provisioning_proposal(
        project_id=resolved_project,
        zone=zone,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        provisioning_model=provisioning_model,
        resource_kind=resource_kind,
        owner_email=resolved_owner,
        cluster_name=cluster_name,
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


@mcp.tool(meta=MISSIONS_TOOL_META)
def list_my_requests(owner_email: str = "", limit: int = 25) -> dict:
    """Lists GPU provisioning proposals and provisioned resources belonging strictly to the authenticated user."""
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    reqs = store.list_requests(owner_email=resolved_owner, limit=limit)
    out: dict = {"owner_email": resolved_owner, "count": len(reqs), "requests": reqs}
    if hasattr(store, "list_missions"):
        try:
            missions = store.list_missions(owner_email=resolved_owner, limit=25)
            unread = [
                {
                    "mission_id": m.get("mission_id"),
                    "status": m.get("status"),
                    "summary": m.get("unread_alert_summary") or m.get("last_summary"),
                    "linked_request_id": m.get("linked_request_id"),
                }
                for m in missions
                if m.get("unread_alert")
            ]
            if unread:
                out["unread_background_alerts"] = unread
        except Exception:
            pass
    return out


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

    is_peer_approval = False
    peer_threshold = get_peer_approval_threshold_usd()
    try:
        doc = store.get_request(request_id=request_id, owner_email=resolved_owner)
    except PermissionError:
        if peer_threshold > 0 and get_user_role(resolved_owner) in ("APPROVER", "ADMIN"):
            candidate_doc = store.get_request(request_id=request_id, owner_email=None)
            if (
                candidate_doc
                and candidate_doc.get("status") == "AWAITING_APPROVAL"
                and float(candidate_doc.get("est_hourly_usd") or 0.0) > peer_threshold
            ):
                doc = candidate_doc
                is_peer_approval = True
            else:
                raise
        else:
            raise

    if not doc:
        return {"approved": False, "error": f"Request '{request_id}' not found."}
    if doc.get("status") != "AWAITING_APPROVAL":
        return {
            "approved": False,
            "error": f"Request '{request_id}' cannot be approved from status '{doc.get('status')}'.",
        }

    ok_guard, guard_msg = check_approval_guardrails(store, doc, resolved_owner)
    if not ok_guard:
        return {"approved": False, "error": guard_msg}

    if call_source != "web_ui":
        if not is_chat_approval_allowed():
            return {
                "approved": False,
                "error": (
                    "Chat approval is disabled by organization policy (ALLOW_CHAT_APPROVAL=false). "
                    "Open the Capacity Hunter Web Dashboard -> Tab 1 (My Proposals & Approvals) to click Accept."
                ),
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

    if is_peer_approval:
        claimed = store.claim_for_provisioning(
            request_id=request_id,
            owner_email=resolved_owner,
            call_source=call_source,
            allow_peer_approval=True,
        )
    else:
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


@mcp.tool()
def start_background_hunt(
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY",
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL",
    duration_days: int = 7,
    poll_interval_minutes: int = 5,
    action_mode: Literal["NOTIFY_ONLY", "NOTIFY_AND_PROPOSE", "AUTO_PROVISION"] = "NOTIFY_AND_PROPOSE",
    resource_kind: Literal["VM_INSTANCE", "RESERVATION", "TPU_QUEUED_RESOURCE", "GKE_NODE_POOL", "FUTURE_RESERVATION"] = "VM_INSTANCE",
    provisioning_model: Optional[Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"]] = None,
    max_hourly_usd: Optional[float] = None,
    min_spot_obtainability: float = 0.4,
    min_score: int = 40,
    preferred_zones: Optional[list[str]] = None,
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
    check_calendar_mode: bool = True,
    calendar_min_days: int = 1,
    calendar_max_days: int = 7,
    calendar_start_window_days: int = 30,
    notify_email: str = "",
    confirm_auto_provision: bool = False,
    project_id: str = "",
    project_ids: Optional[list[str]] = None,
    owner_email: str = "",
) -> dict:
    """
    Starts an autonomous background GPU hunting mission that runs continuously inside your GCP project
    (via Cloud Scheduler + Firestore) for 1 to 30 days (default 7 days) until capacity is found or TTL expires.
    Action modes:
      - NOTIFY_AND_PROPOSE (default, $0 spend): creates a locked AWAITING_APPROVAL proposal and emails you.
      - NOTIFY_ONLY ($0 spend): emails you when capacity meets your criteria.
      - AUTO_PROVISION (opt-in, requires Live Provisioning + max_hourly_usd cap + explicit user confirmation):
        immediately creates the VM/Reservation with automatic zone failover on stockout and emails you once secured.
    Leave project_id and notify_email empty to use the deployed project and your authenticated email.
    """
    resolved_project = _resolve_project_id(project_id)
    resolved_owner = _effective_owner(owner_email)
    ok_prop, role_or_err = check_propose_allowed(resolved_owner)
    if not ok_prop:
        raise PermissionError(role_or_err)
    target_email = (notify_email or resolved_owner).strip().lower()
    call_source = CURRENT_CALL_SOURCE.get()

    validation = validate_mission_spec(
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        resource_kind=resource_kind,
        provisioning_model=provisioning_model,
        action_mode=action_mode,
        max_hourly_usd=max_hourly_usd,
        duration_days=duration_days,
    )

    # Extra confirmation gate when AI chat requests billable AUTO_PROVISION
    if action_mode == "AUTO_PROVISION" and call_source != "web_ui" and not confirm_auto_provision:
        shape = validation["shape"]
        spec = validation["spec"]
        return {
            "started": False,
            "confirmation_required": True,
            "action_mode": "AUTO_PROVISION",
            "gpu_type": gpu_type,
            "gpu_display": spec.display_name,
            "machine_type": shape.machine_type,
            "vm_count": shape.vm_count,
            "total_gpus": shape.total_gpus,
            "max_hourly_usd": max_hourly_usd,
            "est_ondemand_hourly_usd": validation["est_ondemand_hourly_usd"],
            "est_spot_hourly_usd": validation["est_spot_hourly_usd"],
            "duration_days": duration_days,
            "notify_email": target_email,
            "instruction": (
                f"AUTO_PROVISION will automatically create a billable {resource_kind} "
                f"({shape.vm_count}x {shape.machine_type} / {shape.total_gpus}x {spec.display_name}) "
                f"up to ${float(max_hourly_usd):.2f}/hr as soon as capacity appears over the next {duration_days} day(s). "
                "Ask the user to explicitly confirm this budget cap, then re-call start_background_hunt with confirm_auto_provision=True."
            ),
        }

    poll_seconds = max(300, min(int(poll_interval_minutes) * 60, 86400))
    clean_zones = [str(z).strip() for z in (preferred_zones or []) if str(z).strip()]
    store = get_firestore_store()
    mission = store.create_mission({
        "owner_email": resolved_owner,
        "project_id": resolved_project,
        "project_ids": [str(p).strip() for p in (project_ids or []) if str(p).strip()],
        "gpu_type": gpu_type,
        "gpu_count": gpu_count,
        "consumption_model": consumption_model,
        "geo_constraint": geo_constraint,
        "preferred_zones": clean_zones,
        "allow_fallback": allow_fallback,
        "gcs_bucket_region": gcs_bucket_region,
        "action_mode": action_mode,
        "resource_kind": resource_kind,
        "provisioning_model": provisioning_model,
        "max_hourly_usd": max_hourly_usd,
        "min_spot_obtainability": min_spot_obtainability,
        "min_score": min_score,
        "duration_days": duration_days,
        "poll_interval_seconds": poll_seconds,
        "check_calendar_mode": check_calendar_mode,
        "calendar_min_days": calendar_min_days,
        "calendar_max_days": calendar_max_days,
        "calendar_start_window_days": calendar_start_window_days,
        "notify_email": target_email,
    })

    # Run an immediate initial check so the user gets instant feedback on attempt #1
    initial_check: dict | None = None
    try:
        initial_check = run_worker_tick(
            store,
            mission_id=mission["mission_id"],
            owner_email=resolved_owner,
            force=True,
        )
        refreshed = store.get_mission(mission["mission_id"], owner_email=resolved_owner)
        if refreshed:
            mission = refreshed
    except Exception as exc:
        initial_check = {"warning": f"Initial check deferred to Cloud Scheduler: {exc}"}

    return {
        "started": True,
        "mission": mission,
        "initial_check": initial_check,
        "notification_channels": get_notification_channels_status(store, resolved_owner),
        "email_delivery": get_email_config_status(),
    }


@mcp.tool(meta=MISSIONS_PANE_TOOL_META)
def list_background_hunts(
    status: str = "",
    owner_email: str = "",
    limit: int = 25,
) -> dict:
    """Lists your background GPU hunting missions, attempt counts, best zones seen, and unread findings."""
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    missions = store.list_missions(
        owner_email=resolved_owner,
        status=status.strip().upper() or None,
        limit=limit,
    )
    return {
        "owner_email": resolved_owner,
        "summary": summarize_missions(missions),
        "notification_channels": get_notification_channels_status(store, resolved_owner),
        "email_delivery": get_email_config_status(),
        "missions": missions,
    }


@mcp.tool()
def get_background_hunt_details(mission_id: str, owner_email: str = "") -> dict:
    """Returns full status, recent audit events, and email alerts for one background hunt mission."""
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    mission = store.get_mission(mission_id=mission_id, owner_email=resolved_owner)
    if not mission:
        return {"found": False, "error": f"Mission '{mission_id}' not found."}
    events = store.list_mission_events(mission_id=mission_id, owner_email=resolved_owner, limit=50)
    notifications = store.list_notification_logs(owner_email=resolved_owner, mission_id=mission_id, limit=25)
    linked_request = None
    if mission.get("linked_request_id"):
        try:
            linked_request = store.get_request(mission["linked_request_id"], owner_email=resolved_owner)
        except Exception:
            linked_request = None
    return {
        "found": True,
        "mission": mission,
        "linked_request": linked_request,
        "events": events,
        "notifications": notifications,
    }


@mcp.tool()
def update_background_hunt(
    mission_id: str,
    action: Literal["PAUSE", "RESUME", "CANCEL"],
    owner_email: str = "",
) -> dict:
    """Pauses, resumes, or cancels one of your background GPU hunting missions."""
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    mission = store.get_mission(mission_id=mission_id, owner_email=resolved_owner)
    if not mission:
        return {"updated": False, "error": f"Mission '{mission_id}' not found."}

    current_status = str(mission.get("status") or "").upper()
    act = action.upper()
    if act == "PAUSE":
        if current_status != "ACTIVE":
            return {"updated": False, "error": f"Only ACTIVE missions can be paused (current: {current_status})."}
        updated = store.update_mission(
            mission_id,
            {"status": "PAUSED", "lease_until": None, "lease_owner": None, "last_summary": "Paused by user."},
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=resolved_owner,
            event_type="PAUSED",
            summary="Mission paused by user.",
        )
        return {"updated": True, "mission": updated}

    if act == "RESUME":
        if current_status not in ("PAUSED", "MATCH_FOUND", "FAILED"):
            return {
                "updated": False,
                "error": f"Only PAUSED, MATCH_FOUND, or FAILED missions can be resumed (current: {current_status}).",
            }
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).isoformat()
        updated = store.update_mission(
            mission_id,
            {
                "status": "ACTIVE",
                "next_check_at": now_iso,
                "lease_until": None,
                "lease_owner": None,
                "last_summary": "Resumed by user — queued for next check.",
            },
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=resolved_owner,
            event_type="RESUMED",
            summary="Mission resumed by user.",
        )
        return {"updated": True, "mission": updated}

    if act == "CANCEL":
        if current_status in ("COMPLETED", "CANCELLED"):
            return {"updated": False, "error": f"Mission is already {current_status}."}
        updated = store.update_mission(
            mission_id,
            {"status": "CANCELLED", "lease_until": None, "lease_owner": None, "last_summary": "Cancelled by user."},
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=resolved_owner,
            event_type="CANCELLED",
            summary="Mission cancelled by user.",
        )
        return {"updated": True, "mission": updated}

    return {"updated": False, "error": f"Unsupported action '{action}'."}


@mcp.tool()
def run_background_hunt_now(mission_id: str, owner_email: str = "") -> dict:
    """Runs an immediate probe cycle right now for one of your ACTIVE background hunt missions."""
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    result = run_worker_tick(store, mission_id=mission_id, owner_email=resolved_owner, force=True)
    mission = store.get_mission(mission_id=mission_id, owner_email=resolved_owner)
    return {"tick": result, "mission": mission}


@mcp.tool(meta=MISSIONS_TOOL_META)
def analyze_mission_with_ai(
    mission_id: str,
    notify_channels: bool = False,
    owner_email: str = "",
) -> dict:
    """
    Runs Vertex AI (Gemini Flash) escalation analysis on an existing background hunt mission,
    diagnosing quota=0 vs stockout walls and recommending concrete GPU/Cloud TPU/CPU pivot options
    with true VM hourly pricing. Set notify_channels=True to also push the advisory to Slack/Chat/Email.
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    return _analyze_mission_with_ai(
        store,
        mission_id=mission_id,
        owner_email=resolved_owner,
        notify_channels=notify_channels,
    )


@mcp.tool()
def list_my_alerts(
    mission_id: str = "",
    mark_read: bool = False,
    owner_email: str = "",
    limit: int = 25,
) -> dict:
    """Lists email alerts and findings generated by your background hunt missions."""
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    logs = store.list_notification_logs(
        owner_email=resolved_owner,
        mission_id=mission_id.strip() or None,
        limit=limit,
    )
    marked = 0
    if mark_read:
        marked = store.mark_notifications_read(resolved_owner, mission_id=mission_id.strip() or None)
    return {
        "owner_email": resolved_owner,
        "count": len(logs),
        "unread_count": sum(1 for item in logs if not item.get("read")),
        "marked_read": marked,
        "email_delivery": get_email_config_status(),
        "alerts": logs,
    }


@mcp.tool()
def send_test_email_alert(to_email: str = "", owner_email: str = "") -> dict:
    """Sends a test email notification (and logs it in Firestore) to verify email delivery configuration."""
    resolved_owner = _effective_owner(owner_email)
    target = (to_email or resolved_owner).strip().lower()
    store = get_firestore_store()
    cfg = get_email_config_status()
    res = send_and_log_email(
        store=store,
        owner_email=resolved_owner,
        to_email=target,
        event_type="TEST",
        headline="Test Email Notification from Capacity Hunter v2",
        summary="This is a test alert confirming your Capacity Hunter background agent email pipeline.",
        facts=[
            ("Recipient", target),
            ("Delivery Provider", str(cfg.get("provider"))),
            ("Configured", str(cfg.get("configured"))),
        ],
        next_steps=[
            "You are ready to launch 7-day autonomous background GPU hunts from Claude or the Web Dashboard.",
        ],
    )
    return {
        "ok": res["ok"],
        "status": res["status"],
        "provider": res["provider"],
        "error": res.get("error", ""),
        "config": cfg,
        "notification": res["notification"],
    }


@mcp.tool()
def configure_slack_notifications(
    webhook_url: str = "",
    send_test: bool = True,
    owner_email: str = "",
) -> dict:
    """
    Connects (or disconnects, if webhook_url is empty) a Slack Incoming Webhook URL
    so the Capacity Hunter background bot posts rich Block Kit cards directly into your Slack channel.
    Create one at https://api.slack.com/apps -> Incoming Webhooks -> https://hooks.slack.com/services/...
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    clean_url = validate_slack_webhook_url(webhook_url)
    store.save_user_notification_settings(resolved_owner, slack_webhook_url=clean_url)
    channels = get_notification_channels_status(store, resolved_owner)

    if not clean_url:
        return {
            "configured": False,
            "channel": "slack",
            "disconnected": True,
            "notification_channels": channels,
        }

    test_res: dict | None = None
    if send_test:
        test_res = send_and_log_slack(
            store=store,
            owner_email=resolved_owner,
            webhook_url=clean_url,
            event_type="TEST",
            headline="Capacity Hunter Bot Connected to Slack!",
            summary="Your autonomous 7-day GPU hunting bot is now connected to this Slack channel.",
            facts=[
                ("Account", resolved_owner),
                ("Channel", "Slack Incoming Webhook"),
                ("Status", "Ready to alert when GPUs appear"),
            ],
            next_steps=[
                "Start a 7-day background hunt in Tab 3 (Background Hunts) or ask Claude.",
                "When matching GPUs appear, this bot will immediately post a card here with cost and approval links.",
            ],
        )

    return {
        "configured": True,
        "channel": "slack",
        "notification_channels": channels,
        "test_delivery": test_res,
    }


@mcp.tool()
def configure_google_chat_notifications(
    webhook_url: str = "",
    send_test: bool = True,
    owner_email: str = "",
) -> dict:
    """
    Connects (or disconnects, if webhook_url is empty) a Google Chat Space Incoming Webhook URL
    so the Capacity Hunter background bot posts rich alert cards directly into your Google Chat Space.
    In Google Chat: open a Space -> Apps & integrations -> Add webhooks -> copy the https://chat.googleapis.com/... URL.
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    clean_url = validate_google_chat_webhook_url(webhook_url)
    store.save_user_notification_settings(resolved_owner, google_chat_webhook_url=clean_url)
    channels = get_notification_channels_status(store, resolved_owner)

    if not clean_url:
        return {
            "configured": False,
            "channel": "google_chat",
            "disconnected": True,
            "notification_channels": channels,
        }

    test_res: dict | None = None
    if send_test:
        test_res = send_and_log_google_chat(
            store=store,
            owner_email=resolved_owner,
            webhook_url=clean_url,
            event_type="TEST",
            headline="Capacity Hunter Bot Connected!",
            summary="Your autonomous 7-day GPU hunting bot is now connected to this Google Chat Space.",
            facts=[
                ("Account", resolved_owner),
                ("Channel", "Google Chat Incoming Webhook"),
                ("Status", "Ready to alert when GPUs appear"),
            ],
            next_steps=[
                "Start a 7-day background hunt in Tab 3 (Background Hunts) or ask Claude.",
                "When matching GPUs appear, this bot will immediately post a card here with cost and approval links.",
            ],
        )

    return {
        "configured": True,
        "channel": "google_chat",
        "notification_channels": channels,
        "test_delivery": test_res,
    }


@mcp.tool()
def configure_teams_notifications(
    webhook_url: str = "",
    send_test: bool = True,
    owner_email: str = "",
) -> dict:
    """
    Connects (or disconnects, if webhook_url is empty) a Microsoft Teams Incoming Webhook / Power Automate
    Workflow URL so Capacity Hunter posts Adaptive Cards directly into your Teams channel.
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    clean_url = validate_teams_webhook_url(webhook_url)
    store.save_user_notification_settings(resolved_owner, teams_webhook_url=clean_url)
    channels = get_notification_channels_status(store, resolved_owner)

    if not clean_url:
        return {
            "configured": False,
            "channel": "teams",
            "disconnected": True,
            "notification_channels": channels,
        }

    test_res: dict | None = None
    if send_test:
        test_res = send_and_log_teams(
            store=store,
            owner_email=resolved_owner,
            webhook_url=clean_url,
            event_type="TEST",
            headline="Capacity Hunter Bot Connected to Microsoft Teams!",
            summary="Your autonomous 7-day GPU/TPU hunting bot is now connected to this Microsoft Teams channel.",
            facts=[
                ("Account", resolved_owner),
                ("Channel", "Microsoft Teams Adaptive Card"),
                ("Status", "Ready to alert when GPUs/TPUs appear"),
            ],
            next_steps=[
                "Start a 7-day background hunt in Antigravity, Claude, or the Web Dashboard.",
            ],
        )

    return {
        "configured": True,
        "channel": "teams",
        "notification_channels": channels,
        "test_delivery": test_res,
    }


@mcp.tool()
def get_enterprise_governance_status(owner_email: str = "") -> dict:
    """
    Returns your effective Enterprise RBAC role (VIEWER/REQUESTER/APPROVER/ADMIN), active org-wide hourly
    FinOps burn vs ORG_MAX_HOURLY_USD, 4-eyes peer approval threshold, configured multi-project targets,
    provisioning profile (Shared VPC/No-External-IP/FinOps labels), Vertex AI monthly self-cost telemetry,
    and connected notification channels.
    """
    resolved_owner = _effective_owner(owner_email)
    store = get_firestore_store()
    burn = compute_org_active_hourly_burn(store)
    org_cap = get_org_max_hourly_usd()
    peer_threshold = get_peer_approval_threshold_usd()
    vertex_usage = (
        store.get_vertex_ai_usage_summary()
        if hasattr(store, "get_vertex_ai_usage_summary")
        else {"escalations_count": 0, "est_monthly_cost_usd": 0.0}
    )
    default_project = os.getenv("GOOGLE_CLOUD_PROJECT", "")
    return {
        "user_email": resolved_owner,
        "role": get_user_role(resolved_owner),
        "org_finops": {
            "active_hourly_usd": burn["active_hourly_usd"],
            "active_resource_count": burn["active_resource_count"],
            "org_max_hourly_usd": org_cap,
            "remaining_hourly_headroom_usd": round(max(0.0, org_cap - burn["active_hourly_usd"]), 2) if org_cap > 0 else None,
            "peer_approval_above_usd": peer_threshold,
            "four_eyes_enabled": peer_threshold > 0,
        },
        "target_projects": get_configured_target_projects(default_project),
        "provisioning_profile": get_provisioning_profile(default_project),
        "vertex_ai_usage": vertex_usage,
        "notification_channels": get_notification_channels_status(store, resolved_owner),
    }


if __name__ == "__main__":
    transport = os.getenv("MCP_TRANSPORT", "streamable-http")
    mcp.run(transport=transport)
