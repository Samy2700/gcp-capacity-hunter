from datetime import datetime, timedelta, timezone
import os
from typing import Any
import uuid

from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape
from gpu_hunter_mcp.gcp_collector import (
    get_configured_target_projects,
    run_calendar_mode_check,
    run_gpu_hunt,
    run_multi_project_hunt,
)
from gpu_hunter_mcp.governance import (
    check_approval_guardrails,
    detect_idle_provisioned_resources,
)
from gpu_hunter_mcp.notifier import send_and_log_notification
from gpu_hunter_mcp.provisioner import (
    build_provisioning_proposal,
    execute_gcp_provisioning,
    sync_gcp_operation_status,
)
from gpu_hunter_mcp.vertex_advisor import (
    format_escalation_notification,
    generate_escalation_advice,
    should_trigger_ai_escalation,
)

ZONE_FAILOVER_COOLDOWN_MINUTES = 30
MAX_AUTO_PROVISION_ZONES_PER_TICK = 3

_STOCKOUT_KEYWORDS = (
    "ZONE_RESOURCE_POOL_EXHAUSTED",
    "RESOURCE_EXHAUSTED",
    "DOES NOT HAVE ENOUGH RESOURCES",
    "INSUFFICIENT_CAPACITY",
    "STOCKOUT",
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _is_live_provisioning_enabled() -> bool:
    return os.getenv("ENABLE_LIVE_PROVISIONING", "false").strip().lower() == "true"


def _is_stockout_error(err_msg: str) -> bool:
    upper = (err_msg or "").upper()
    return any(tok in upper for tok in _STOCKOUT_KEYWORDS)


def _prune_cooldown_zones(raw_cooldowns: dict[str, Any] | None, now_dt: datetime) -> dict[str, str]:
    active: dict[str, str] = {}
    if not isinstance(raw_cooldowns, dict):
        return active
    for zone, until_iso in raw_cooldowns.items():
        dt = _parse_iso(str(until_iso))
        if dt and dt > now_dt:
            active[str(zone)] = dt.isoformat()
    return active


def _resolve_provisioning_model_for_option(mission: dict[str, Any], opt: dict[str, Any]) -> str:
    kind = str(mission.get("resource_kind") or "VM_INSTANCE").upper()
    if kind == "RESERVATION":
        return "ON_DEMAND"
    explicit = str(mission.get("provisioning_model") or "").upper()
    if explicit in ("ON_DEMAND", "SPOT", "DWS_FLEX_START"):
        return explicit
    path = str(opt.get("consumption_path") or "").upper()
    if path == "SPOT":
        return "SPOT"
    if path in ("ON_DEMAND", "RESERVATION"):
        return "ON_DEMAND"
    return "DWS_FLEX_START"


def select_matching_candidates(
    mission: dict[str, Any],
    options: list[dict[str, Any]],
    *,
    active_cooldowns: dict[str, str],
) -> list[dict[str, Any]]:
    """
    Deterministic filter over live hunt options according to mission constraints:
    - Excludes zones currently in stockout failover cooldown
    - Respects preferred_zones (if specified)
    - Requires self-service quota readiness (not QUOTA_INCREASE_NEEDED)
    - Enforces min_score, max_hourly_usd, and min_spot_obtainability (for SPOT paths)
    """
    preferred = {str(z).strip().lower() for z in (mission.get("preferred_zones") or []) if str(z).strip()}
    min_score = int(mission.get("min_score") if mission.get("min_score") is not None else 40)
    min_spot = float(mission.get("min_spot_obtainability") if mission.get("min_spot_obtainability") is not None else 0.4)
    max_hourly = mission.get("max_hourly_usd")
    max_hourly_val = float(max_hourly) if max_hourly is not None else None
    resource_kind = str(mission.get("resource_kind") or "VM_INSTANCE").upper()

    matched: list[dict[str, Any]] = []
    for opt in options:
        zone = str(opt.get("zone") or "")
        if not zone or zone in active_cooldowns:
            continue
        if preferred and zone.lower() not in preferred:
            continue
        approval = str(opt.get("approval_type") or "")
        path = str(opt.get("consumption_path") or "").upper()
        if not approval.startswith("Self-Service") or path == "QUOTA_INCREASE_NEEDED":
            continue
        if resource_kind == "RESERVATION" and path not in ("ON_DEMAND", "RESERVATION"):
            if float(opt.get("quota_od_free") or 0) < float(opt.get("total_gpus") or 1):
                continue
        score = int(opt.get("score") or 0)
        if score < min_score:
            continue
        est_hr = float(opt.get("est_hourly_usd") or 0.0)
        if max_hourly_val is not None and est_hr > max_hourly_val:
            continue
        if path in ("SPOT", "DWS_FLEX_START") and min_spot > 0:
            obt = opt.get("spot_obtainability")
            if obt is not None and float(obt) < min_spot:
                continue
        matched.append(opt)

    matched.sort(key=lambda x: (-int(x.get("score") or 0), float(x.get("est_hourly_usd") or 0.0)))
    return matched


def _compact_candidate(opt: dict[str, Any] | None) -> dict[str, Any] | None:
    if not opt:
        return None
    return {
        "zone": opt.get("zone"),
        "region": opt.get("region"),
        "gpu_type": opt.get("gpu_type"),
        "gpu_display": opt.get("gpu_display"),
        "machine_type": opt.get("machine_type"),
        "vm_count": opt.get("vm_count", 1),
        "total_gpus": opt.get("total_gpus"),
        "consumption_path": opt.get("consumption_path"),
        "score": opt.get("score"),
        "est_hourly_usd": opt.get("est_hourly_usd"),
        "spot_obtainability": opt.get("spot_obtainability"),
        "quota_od_free": opt.get("quota_od_free"),
        "quota_spot_free": opt.get("quota_spot_free"),
    }


def _can_notify_now(mission: dict[str, Any], now_dt: datetime) -> bool:
    last_dt = _parse_iso(mission.get("last_notified_at"))
    if not last_dt:
        return True
    cooldown_min = int(mission.get("notify_cooldown_minutes") or 60)
    return now_dt >= (last_dt + timedelta(minutes=cooldown_min))


def sync_all_provisioning_requests(store: Any) -> dict[str, Any]:
    """
    Auto-syncs all in-flight PROVISIONING requests against GCP Compute Engine operations.
    Handles mission completion notifications AND automatic zone failover if an AUTO_PROVISION
    operation fails due to stockout.
    """
    in_flight = store.list_provisioning_requests(limit=100)
    synced = 0
    provisioned = 0
    failed = 0
    failovers = 0

    for doc in in_flight:
        req_id = doc["request_id"]
        owner = doc.get("owner_email", "")
        sync_res = sync_gcp_operation_status(doc)
        if not sync_res.get("updated"):
            continue
        synced += 1
        new_status = str(sync_res.get("status") or "").upper()
        extra: dict[str, Any] = {}
        if sync_res.get("error"):
            extra["error"] = sync_res["error"]
        if sync_res.get("operation_note"):
            extra["operation_note"] = sync_res["operation_note"]

        updated_req = store.update_request_status(
            req_id,
            new_status,
            extra=extra,
            actor="background_agent",
            note=sync_res.get("operation_note") or sync_res.get("error") or "Auto-synced by background agent",
        )
        linked_mission = store.find_mission_by_linked_request(req_id)

        if new_status == "PROVISIONED":
            provisioned += 1
            notify_to = (linked_mission.get("notify_email") if linked_mission else None) or owner
            if linked_mission:
                store.update_mission(
                    linked_mission["mission_id"],
                    {
                        "status": "COMPLETED",
                        "lease_until": None,
                        "lease_owner": None,
                        "last_summary": (
                            f"Provisioned {updated_req.get('gpu_count')}x {updated_req.get('gpu_type')} "
                            f"({updated_req.get('gcp_resource_name')}) in {updated_req.get('zone')}."
                        ),
                        "unread_alert": True,
                        "unread_alert_summary": f"Provisioned {updated_req.get('gcp_resource_name')} in {updated_req.get('zone')}",
                        "last_notified_at": _now_utc().isoformat(),
                    },
                )
                store.add_mission_event(
                    mission_id=linked_mission["mission_id"],
                    owner_email=owner,
                    event_type="PROVISIONED",
                    summary=f"GCP confirmed {updated_req.get('resource_kind')} '{updated_req.get('gcp_resource_name')}' in {updated_req.get('zone')}.",
                    details={"request_id": req_id, "zone": updated_req.get("zone")},
                )
            send_and_log_notification(
                store=store,
                owner_email=owner,
                to_email=notify_to,
                event_type="PROVISIONED",
                headline=f"GPU Capacity Provisioned: {updated_req.get('gpu_count')}x {updated_req.get('gpu_type')} in {updated_req.get('zone')}",
                summary="Your GCP Compute Engine provisioning operation completed successfully.",
                facts=[
                    ("Resource Name", str(updated_req.get("gcp_resource_name") or req_id)),
                    ("Resource Kind", str(updated_req.get("resource_kind") or "VM_INSTANCE")),
                    ("Zone", str(updated_req.get("zone") or "")),
                    ("Machine Shape", f"{updated_req.get('vm_count', 1)}x {updated_req.get('machine_type')}"),
                    ("Provisioning Model", str(updated_req.get("provisioning_model") or "")),
                    ("Est. Hourly Cost", f"${float(updated_req.get('est_hourly_usd') or 0):.2f}/hr"),
                ],
                next_steps=[
                    "Open Capacity Hunter Web Dashboard -> Tab 1 to view the GCP Console link or tear down when finished.",
                ],
                mission_id=linked_mission["mission_id"] if linked_mission else None,
                request_id=req_id,
            )

        elif new_status == "FAILED":
            failed += 1
            err_msg = str(sync_res.get("error") or "Provisioning failed in GCP.")
            if linked_mission and str(linked_mission.get("action_mode") or "").upper() == "AUTO_PROVISION" and _is_stockout_error(err_msg):
                now_dt = _now_utc()
                cooldowns = _prune_cooldown_zones(linked_mission.get("cooldown_zones"), now_dt)
                failed_zone = str(updated_req.get("zone") or "")
                if failed_zone:
                    cooldowns[failed_zone] = (now_dt + timedelta(minutes=ZONE_FAILOVER_COOLDOWN_MINUTES)).isoformat()
                store.update_mission(
                    linked_mission["mission_id"],
                    {
                        "status": "ACTIVE",
                        "cooldown_zones": cooldowns,
                        "linked_request_id": None,
                        "next_check_at": now_dt.isoformat(),
                        "lease_until": None,
                        "lease_owner": None,
                        "last_summary": f"Zone {failed_zone} stocked out during provisioning; failing over to next zone.",
                    },
                )
                store.add_mission_event(
                    mission_id=linked_mission["mission_id"],
                    owner_email=owner,
                    event_type="ZONE_FAILOVER",
                    summary=f"Zone {failed_zone} hit stockout ({err_msg[:180]}); cooled down for {ZONE_FAILOVER_COOLDOWN_MINUTES}m and resumed hunting.",
                    details={"failed_zone": failed_zone, "request_id": req_id},
                )
                failovers += 1
            elif linked_mission:
                store.update_mission(
                    linked_mission["mission_id"],
                    {
                        "status": "FAILED",
                        "lease_until": None,
                        "lease_owner": None,
                        "last_summary": f"Provisioning failed: {err_msg[:220]}",
                        "unread_alert": True,
                        "unread_alert_summary": f"Provisioning failed: {err_msg[:140]}",
                        "last_notified_at": _now_utc().isoformat(),
                    },
                )
                store.add_mission_event(
                    mission_id=linked_mission["mission_id"],
                    owner_email=owner,
                    event_type="FAILED",
                    summary=f"Provisioning failed: {err_msg[:220]}",
                    details={"request_id": req_id},
                )
                send_and_log_notification(
                    store=store,
                    owner_email=owner,
                    to_email=linked_mission.get("notify_email") or owner,
                    event_type="FAILED",
                    headline=f"Background Hunt Failed: {updated_req.get('gpu_count')}x {updated_req.get('gpu_type')}",
                    summary=f"GCP rejected the provisioning attempt with a non-stockout error: {err_msg[:300]}",
                    facts=[
                        ("Mission ID", linked_mission["mission_id"]),
                        ("Zone", str(updated_req.get("zone") or "")),
                        ("Request ID", req_id),
                    ],
                    next_steps=["Inspect quota/IAM in GCP Console or resume/start a new mission with adjusted settings."],
                    mission_id=linked_mission["mission_id"],
                    request_id=req_id,
                )

    return {
        "checked": len(in_flight),
        "synced": synced,
        "provisioned": provisioned,
        "failed": failed,
        "failovers": failovers,
    }


def _handle_auto_provision(
    *,
    store: Any,
    mission: dict[str, Any],
    candidates: list[dict[str, Any]],
    active_cooldowns: dict[str, str],
    now_dt: datetime,
    attempt_count: int,
) -> dict[str, Any]:
    """Attempts budget-capped auto-provisioning with automatic zone failover across top candidates."""
    mission_id = mission["mission_id"]
    owner = mission["owner_email"]
    notify_to = mission.get("notify_email") or owner
    project_id = mission["project_id"]
    resource_kind = str(mission.get("resource_kind") or "VM_INSTANCE").upper()
    max_hourly = mission.get("max_hourly_usd")
    cooldowns = dict(active_cooldowns)

    # Hard safety check: if server is read-only or budget cap missing, downgrade safely to NOTIFY_AND_PROPOSE
    if not _is_live_provisioning_enabled() or max_hourly is None:
        reason = (
            "ENABLE_LIVE_PROVISIONING is false on server"
            if not _is_live_provisioning_enabled()
            else "max_hourly_usd budget cap not set"
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=owner,
            event_type="MATCH_FOUND",
            summary=f"AUTO_PROVISION downgraded to NOTIFY_AND_PROPOSE ({reason}).",
            details={"reason": reason},
        )
        return _handle_notify_and_propose(
            store=store,
            mission=mission,
            best=candidates[0],
            now_dt=now_dt,
            attempt_count=attempt_count,
            downgrade_note=f"Auto-provision skipped ({reason}); created $0 proposal instead.",
        )

    tried = 0
    for opt in candidates[:MAX_AUTO_PROVISION_ZONES_PER_TICK]:
        tried += 1
        zone = opt["zone"]
        target_project = str(opt.get("project_id") or project_id)
        prov_model = _resolve_provisioning_model_for_option(mission, opt)
        proposal_payload = build_provisioning_proposal(
            project_id=target_project,
            zone=zone,
            gpu_type=opt["gpu_type"],
            gpu_count=int(mission.get("gpu_count") or opt.get("total_gpus") or 1),
            provisioning_model=prov_model,
            resource_kind=resource_kind,
            owner_email=owner,
        )
        if float(proposal_payload.get("est_hourly_usd") or 0.0) > float(max_hourly):
            continue

        # Enforce org-wide hourly FinOps burn cap & RBAC guardrails before auto-provisioning
        ok_guard, guard_reason = check_approval_guardrails(store, proposal_payload, owner)
        if not ok_guard:
            store.add_mission_event(
                mission_id=mission_id,
                owner_email=owner,
                event_type="MATCH_FOUND",
                summary=f"AUTO_PROVISION downgraded to NOTIFY_AND_PROPOSE ({guard_reason}).",
                details={"reason": guard_reason},
            )
            return _handle_notify_and_propose(
                store=store,
                mission=mission,
                best=opt,
                now_dt=now_dt,
                attempt_count=attempt_count,
                downgrade_note=f"Auto-provision blocked by governance guardrail ({guard_reason}); created $0 proposal instead.",
            )

        proposal_payload["mission_id"] = mission_id
        created_req = store.create_request(proposal_payload)
        req_id = created_req["request_id"]
        claimed = store.claim_for_provisioning(req_id, owner_email=owner, call_source="background_agent")
        exec_res = execute_gcp_provisioning(claimed)

        if exec_res["ok"]:
            final_status = str(exec_res.get("status") or "PROVISIONED").upper()
            extra: dict[str, Any] = {
                "operation_name": exec_res.get("operation_name", ""),
                "gcp_resource_name": exec_res.get("gcp_resource_name", created_req.get("gcp_resource_name", "")),
                "approval_source": "background_agent",
                "approved_by": owner,
            }
            if exec_res.get("message"):
                extra["operation_note"] = exec_res["message"]
            updated_req = store.update_request_status(
                req_id,
                final_status,
                extra=extra,
                actor="background_agent",
                note=f"Auto-provisioned by background hunt mission {mission_id}",
            )

            if final_status == "PROVISIONED":
                summary = (
                    f"Auto-provisioned {updated_req['gpu_count']}x {updated_req['gpu_type']} "
                    f"({updated_req['gcp_resource_name']}) in {zone} (~${updated_req['est_hourly_usd']:.2f}/hr)."
                )
                updated_mission = store.update_mission(
                    mission_id,
                    {
                        "status": "COMPLETED",
                        "attempt_count": attempt_count,
                        "last_checked_at": now_dt.isoformat(),
                        "last_summary": summary,
                        "best_candidate": _compact_candidate(opt),
                        "cooldown_zones": cooldowns,
                        "linked_request_id": req_id,
                        "lease_until": None,
                        "lease_owner": None,
                        "unread_alert": True,
                        "unread_alert_summary": summary,
                        "last_notified_at": now_dt.isoformat(),
                    },
                )
                store.add_mission_event(
                    mission_id=mission_id,
                    owner_email=owner,
                    event_type="PROVISIONED",
                    summary=summary,
                    details={"request_id": req_id, "zone": zone, "est_hourly_usd": updated_req["est_hourly_usd"]},
                )
                notif = send_and_log_notification(
                    store=store,
                    owner_email=owner,
                    to_email=notify_to,
                    event_type="PROVISIONED",
                    headline=f"Secured {updated_req['gpu_count']}x {updated_req['gpu_type']} in {zone} (${updated_req['est_hourly_usd']:.2f}/hr)",
                    summary=summary,
                    facts=[
                        ("Mission ID", mission_id),
                        ("Resource Name", str(updated_req["gcp_resource_name"])),
                        ("Kind / Model", f"{resource_kind} / {prov_model}"),
                        ("Zone", zone),
                        ("Machine Shape", f"{updated_req.get('vm_count', 1)}x {updated_req['machine_type']}"),
                        ("Est. Hourly Cost", f"${updated_req['est_hourly_usd']:.2f}/hr (cap: ${float(max_hourly):.2f}/hr)"),
                        ("Attempts Before Hit", str(attempt_count)),
                    ],
                    next_steps=[
                        "Verify your VM/Reservation in Capacity Hunter Web Dashboard -> Tab 1 (or GCP Console).",
                        "If you no longer need it, click 'Teardown GCP & Delete' in Tab 1 to stop billing immediately.",
                    ],
                    mission_id=mission_id,
                    request_id=req_id,
                )
                return {
                    "mission_id": mission_id,
                    "outcome": "PROVISIONED",
                    "mission": updated_mission,
                    "request_id": req_id,
                    "notification": notif,
                }

            # Still PROVISIONING in GCP -> next tick will sync & notify when done
            summary = f"Submitted GCP provisioning in {zone} ({updated_req['gcp_resource_name']}); auto-syncing until complete."
            updated_mission = store.update_mission(
                mission_id,
                {
                    "status": "PROVISIONING",
                    "attempt_count": attempt_count,
                    "last_checked_at": now_dt.isoformat(),
                    "last_summary": summary,
                    "best_candidate": _compact_candidate(opt),
                    "cooldown_zones": cooldowns,
                    "linked_request_id": req_id,
                    "lease_until": None,
                    "lease_owner": None,
                },
            )
            store.add_mission_event(
                mission_id=mission_id,
                owner_email=owner,
                event_type="PROVISION_STARTED",
                summary=summary,
                details={"request_id": req_id, "zone": zone, "operation_name": exec_res.get("operation_name", "")},
            )
            return {
                "mission_id": mission_id,
                "outcome": "PROVISIONING",
                "mission": updated_mission,
                "request_id": req_id,
            }

        # Provisioning failed
        err_msg = str(exec_res.get("error") or "Unknown GCP error")
        store.update_request_status(
            req_id,
            "FAILED",
            extra={"error": err_msg, "approval_source": "background_agent", "approved_by": owner},
            actor="background_agent",
            note=err_msg[:220],
        )
        if _is_stockout_error(err_msg):
            cooldowns[zone] = (now_dt + timedelta(minutes=ZONE_FAILOVER_COOLDOWN_MINUTES)).isoformat()
            store.add_mission_event(
                mission_id=mission_id,
                owner_email=owner,
                event_type="ZONE_FAILOVER",
                summary=f"Zone {zone} hit stockout ({err_msg[:160]}); cooling down {ZONE_FAILOVER_COOLDOWN_MINUTES}m and trying next candidate.",
                details={"failed_zone": zone, "request_id": req_id},
            )
            continue

        # Hard non-stockout failure
        summary = f"Auto-provisioning stopped on non-stockout error in {zone}: {err_msg[:220]}"
        updated_mission = store.update_mission(
            mission_id,
            {
                "status": "FAILED",
                "attempt_count": attempt_count,
                "last_checked_at": now_dt.isoformat(),
                "last_summary": summary,
                "cooldown_zones": cooldowns,
                "linked_request_id": req_id,
                "lease_until": None,
                "lease_owner": None,
                "unread_alert": True,
                "unread_alert_summary": summary,
                "last_notified_at": now_dt.isoformat(),
            },
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=owner,
            event_type="FAILED",
            summary=summary,
            details={"zone": zone, "request_id": req_id, "error": err_msg},
        )
        notif = send_and_log_notification(
            store=store,
            owner_email=owner,
            to_email=notify_to,
            event_type="FAILED",
            headline=f"Auto-Provision Failed in {zone}",
            summary=summary,
            facts=[("Mission ID", mission_id), ("Zone", zone), ("Error", err_msg[:300])],
            next_steps=["Review IAM/quota in GCP Console or adjust the mission parameters."],
            mission_id=mission_id,
            request_id=req_id,
        )
        return {"mission_id": mission_id, "outcome": "FAILED", "mission": updated_mission, "notification": notif}

    # All tried zones hit stockout -> keep mission ACTIVE for next poll
    poll_sec = int(mission.get("poll_interval_seconds") or 300)
    next_dt = now_dt + timedelta(seconds=poll_sec)
    summary = f"Tried {tried} candidate zone(s) but hit stockout; cooled down and continuing background hunt."
    updated_mission = store.update_mission(
        mission_id,
        {
            "status": "ACTIVE",
            "attempt_count": attempt_count,
            "last_checked_at": now_dt.isoformat(),
            "next_check_at": next_dt.isoformat(),
            "last_summary": summary,
            "cooldown_zones": cooldowns,
            "lease_until": None,
            "lease_owner": None,
        },
    )
    return {"mission_id": mission_id, "outcome": "FAILOVER_RETRY", "mission": updated_mission}


def _handle_notify_and_propose(
    *,
    store: Any,
    mission: dict[str, Any],
    best: dict[str, Any],
    now_dt: datetime,
    attempt_count: int,
    downgrade_note: str = "",
) -> dict[str, Any]:
    mission_id = mission["mission_id"]
    owner = mission["owner_email"]
    notify_to = mission.get("notify_email") or owner
    project_id = str(best.get("project_id") or mission["project_id"])
    action_mode = str(mission.get("action_mode") or "NOTIFY_AND_PROPOSE").upper()
    zone = best["zone"]
    prov_model = _resolve_provisioning_model_for_option(mission, best)
    resource_kind = str(mission.get("resource_kind") or "VM_INSTANCE").upper()

    linked_req: dict[str, Any] | None = None
    event_type = "MATCH_FOUND"
    next_steps: list[str] = []

    if action_mode in ("NOTIFY_AND_PROPOSE", "AUTO_PROVISION"):
        proposal_payload = build_provisioning_proposal(
            project_id=project_id,
            zone=zone,
            gpu_type=best["gpu_type"],
            gpu_count=int(mission.get("gpu_count") or best.get("total_gpus") or 1),
            provisioning_model=prov_model,
            resource_kind=resource_kind,
            owner_email=owner,
        )
        proposal_payload["mission_id"] = mission_id
        linked_req = store.create_request(proposal_payload)
        event_type = "PROPOSAL_CREATED"
        next_steps = [
            "Review and click 'Accept' in Capacity Hunter Web Dashboard -> Tab 1 (My Proposals & Approvals).",
            (
                f"Or tell Claude: approve request {linked_req['request_id']} "
                f"(confirm_resource_name='{linked_req['gcp_resource_name']}')."
            ),
            "Cost remains $0 until you explicitly approve.",
        ]
    else:
        next_steps = [
            f"Run a proposal in Capacity Hunter Web Dashboard or ask Claude to propose {best['total_gpus']}x {best['gpu_type']} in {zone}.",
        ]

    spot_str = (
        f"{int(round(float(best['spot_obtainability']) * 100))}%"
        if best.get("spot_obtainability") is not None
        else "N/A"
    )
    summary = (
        f"Found {best['total_gpus']}x {best['gpu_display']} ({best['vm_count']}x {best['machine_type']}) "
        f"in {zone} via {best['consumption_path']} (~${float(best['est_hourly_usd']):.2f}/hr, score {best['score']})."
    )
    if downgrade_note:
        summary = f"{summary} {downgrade_note}"

    updated_mission = store.update_mission(
        mission_id,
        {
            "status": "MATCH_FOUND",
            "attempt_count": attempt_count,
            "last_checked_at": now_dt.isoformat(),
            "last_summary": summary,
            "best_candidate": _compact_candidate(best),
            "linked_request_id": linked_req["request_id"] if linked_req else mission.get("linked_request_id"),
            "lease_until": None,
            "lease_owner": None,
            "unread_alert": True,
            "unread_alert_summary": summary,
            "last_notified_at": now_dt.isoformat(),
        },
    )
    store.add_mission_event(
        mission_id=mission_id,
        owner_email=owner,
        event_type=event_type,
        summary=summary,
        details={
            "zone": zone,
            "score": best["score"],
            "est_hourly_usd": best["est_hourly_usd"],
            "request_id": linked_req["request_id"] if linked_req else None,
        },
    )
    facts = [
        ("Mission ID", mission_id),
        ("GPU & Shape", f"{best['total_gpus']}x {best['gpu_display']} ({best['vm_count']}x {best['machine_type']})"),
        ("Zone", zone),
        ("Consumption Path", f"{best['consumption_path']} ({best['approval_type']})"),
        ("Est. Hourly Cost", f"${float(best['est_hourly_usd']):.2f}/hr ($0 spent until approved)"),
        ("Spot Obtainability", spot_str),
        ("Free Quota (OD / Spot)", f"{best.get('quota_od_free', 0):g} / {best.get('quota_spot_free', 0):g}"),
        ("Checks Completed", str(attempt_count)),
    ]
    if linked_req:
        facts.append(("Proposal Request ID", linked_req["request_id"]))
        facts.append(("Locked Resource Name", str(linked_req["gcp_resource_name"])))

    notif = send_and_log_notification(
        store=store,
        owner_email=owner,
        to_email=notify_to,
        event_type=event_type,
        headline=f"Capacity Found: {best['total_gpus']}x {best['gpu_display']} in {zone} (${float(best['est_hourly_usd']):.2f}/hr)",
        summary=summary,
        facts=facts,
        next_steps=next_steps,
        mission_id=mission_id,
        request_id=linked_req["request_id"] if linked_req else None,
    )
    return {
        "mission_id": mission_id,
        "outcome": event_type,
        "mission": updated_mission,
        "request_id": linked_req["request_id"] if linked_req else None,
        "notification": notif,
    }


def evaluate_mission_once(
    store: Any,
    mission: dict[str, Any],
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Evaluates a single claimed ACTIVE mission once against live GCP capacity (and optional Calendar Mode)."""
    now_dt = now_dt or _now_utc()
    mission_id = mission["mission_id"]
    owner = mission["owner_email"]
    notify_to = mission.get("notify_email") or owner
    attempt_count = int(mission.get("attempt_count") or 0) + 1
    expires_dt = _parse_iso(mission.get("expires_at"))

    # 1. TTL expiry check
    if expires_dt and now_dt >= expires_dt:
        summary = f"Mission expired after {mission.get('duration_days', 7)} days ({attempt_count - 1} background checks completed)."
        updated = store.update_mission(
            mission_id,
            {
                "status": "EXPIRED",
                "last_checked_at": now_dt.isoformat(),
                "last_summary": summary,
                "lease_until": None,
                "lease_owner": None,
                "unread_alert": True,
                "unread_alert_summary": summary,
                "last_notified_at": now_dt.isoformat(),
            },
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=owner,
            event_type="EXPIRED",
            summary=summary,
            details={"attempt_count": attempt_count - 1},
        )
        best_seen = mission.get("best_candidate") or {}
        notif = send_and_log_notification(
            store=store,
            owner_email=owner,
            to_email=notify_to,
            event_type="EXPIRED",
            headline=f"Background Hunt Expired: {mission.get('gpu_count')}x {mission.get('gpu_type')}",
            summary=summary,
            facts=[
                ("Mission ID", mission_id),
                ("GPU Target", f"{mission.get('gpu_count')}x {mission.get('gpu_type')} ({mission.get('geo_constraint', 'GLOBAL')})"),
                ("Checks Run", str(attempt_count - 1)),
                ("Best Candidate Seen", f"{best_seen.get('zone', 'None')} (score {best_seen.get('score', '-')})"),
            ],
            next_steps=[
                "Start a new background hunt with wider geo constraints, fallback GPUs, or Calendar Mode enabled.",
            ],
            mission_id=mission_id,
        )
        return {"mission_id": mission_id, "outcome": "EXPIRED", "mission": updated, "notification": notif}

    # 2. Live GCP capacity probe (supports multi-project parallel probing when project_ids is configured)
    cooldowns = _prune_cooldown_zones(mission.get("cooldown_zones"), now_dt)
    raw_pids = [str(p).strip() for p in (mission.get("project_ids") or []) if str(p).strip()]
    if any(p.upper() == "ALL" for p in raw_pids):
        target_projects = get_configured_target_projects(mission["project_id"])
    elif raw_pids:
        target_projects = raw_pids
    else:
        target_projects = [mission["project_id"]]

    if len(target_projects) > 1:
        hunt = run_multi_project_hunt(
            project_ids=target_projects,
            gpu_type=mission["gpu_type"],
            gpu_count=int(mission.get("gpu_count") or 1),
            consumption_model=mission.get("consumption_model") or "ANY",
            geo_constraint=mission.get("geo_constraint") or "GLOBAL",
            allow_fallback=bool(mission.get("allow_fallback", True)),
            gcs_bucket_region=mission.get("gcs_bucket_region"),
            include_capacity_advice=True,
            include_all_options=True,
        )
    else:
        hunt = run_gpu_hunt(
            project_id=target_projects[0],
            gpu_type=mission["gpu_type"],
            gpu_count=int(mission.get("gpu_count") or 1),
            consumption_model=mission.get("consumption_model") or "ANY",
            geo_constraint=mission.get("geo_constraint") or "GLOBAL",
            allow_fallback=bool(mission.get("allow_fallback", True)),
            gcs_bucket_region=mission.get("gcs_bucket_region"),
            include_capacity_advice=True,
            include_all_options=True,
        )
    all_options = hunt.get("all_options") or hunt.get("top_options") or []
    candidates = select_matching_candidates(mission, all_options, active_cooldowns=cooldowns)

    # Record lightweight historical capacity memory rollup for predictive Vertex AI escalations
    if all_options and hasattr(store, "record_zone_capacity_observation"):
        top_obs = candidates[0] if candidates else all_options[0]
        try:
            store.record_zone_capacity_observation(
                zone=str(top_obs.get("zone") or ""),
                gpu_type=str(mission["gpu_type"]),
                matched=bool(candidates),
                score=int(top_obs.get("score") or 0),
                utc_hour=now_dt.hour,
            )
        except Exception:
            pass

    if candidates:
        action_mode = str(mission.get("action_mode") or "NOTIFY_AND_PROPOSE").upper()
        if action_mode == "AUTO_PROVISION":
            return _handle_auto_provision(
                store=store,
                mission=mission,
                candidates=candidates,
                active_cooldowns=cooldowns,
                now_dt=now_dt,
                attempt_count=attempt_count,
            )
        return _handle_notify_and_propose(
            store=store,
            mission=mission,
            best=candidates[0],
            now_dt=now_dt,
            attempt_count=attempt_count,
        )

    # 3. Optional Calendar Mode future reservation window probe (when no immediate live match)
    spec = GPU_CATALOG.get(mission["gpu_type"])
    calendar_windows: list[dict[str, Any]] = []
    if bool(mission.get("check_calendar_mode", True)) and spec and spec.supports_calendar_mode:
        try:
            cal = run_calendar_mode_check(
                project_id=mission["project_id"],
                gpu_type=mission["gpu_type"],
                gpu_count=int(mission.get("gpu_count") or 1),
                geo_constraint=mission.get("geo_constraint") or "GLOBAL",
                min_duration_days=int(mission.get("calendar_min_days") or 1),
                max_duration_days=int(mission.get("calendar_max_days") or 7),
                start_window_days=int(mission.get("calendar_start_window_days") or 30),
            )
            for reg_res in cal.get("results") or []:
                for win in reg_res.get("windows") or []:
                    calendar_windows.append({"region": reg_res.get("region"), **win})
        except Exception:
            calendar_windows = []

    if calendar_windows and _can_notify_now(mission, now_dt):
        w0 = calendar_windows[0]
        poll_sec = int(mission.get("poll_interval_seconds") or 300)
        next_dt = now_dt + timedelta(seconds=poll_sec)
        summary = (
            f"Found {len(calendar_windows)} Calendar Mode reservation window(s): "
            f"{w0.get('zone') or w0.get('region')} from {w0.get('start_time')} to {w0.get('end_time')}."
        )
        updated = store.update_mission(
            mission_id,
            {
                "attempt_count": attempt_count,
                "last_checked_at": now_dt.isoformat(),
                "next_check_at": next_dt.isoformat(),
                "last_summary": summary,
                "best_candidate": _compact_candidate(all_options[0] if all_options else None),
                "cooldown_zones": cooldowns,
                "lease_until": None,
                "lease_owner": None,
                "unread_alert": True,
                "unread_alert_summary": summary,
                "last_notified_at": now_dt.isoformat(),
            },
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=owner,
            event_type="CALENDAR_MATCH",
            summary=summary,
            details={"windows": calendar_windows[:5]},
        )
        notif = send_and_log_notification(
            store=store,
            owner_email=owner,
            to_email=notify_to,
            event_type="CALENDAR_MATCH",
            headline=f"Future Reservation Window Open: {mission.get('gpu_count')}x {spec.display_name}",
            summary=summary,
            facts=[
                ("Mission ID", mission_id),
                ("Zone / Region", str(w0.get("zone") or w0.get("region") or "")),
                ("Window Start", str(w0.get("start_time") or "")),
                ("Window End", str(w0.get("end_time") or "")),
                ("Ready CLI", str(w0.get("future_reservation_cli") or "See Calendar Mode in Web UI")),
            ],
            next_steps=[
                "Submit the Future Reservation using the CLI command above, or keep letting this mission hunt for immediate capacity.",
            ],
            mission_id=mission_id,
        )
        return {"mission_id": mission_id, "outcome": "CALENDAR_MATCH", "mission": updated, "notification": notif}

    # 4. No match yet -> check if Vertex AI Gemini escalation brain should wake up, then reschedule
    poll_sec = int(mission.get("poll_interval_seconds") or 300)
    next_dt = now_dt + timedelta(seconds=poll_sec)
    top0 = all_options[0] if all_options else None
    if top0:
        spot_pct = (
            f", Spot {int(round(float(top0['spot_obtainability']) * 100))}%"
            if top0.get("spot_obtainability") is not None
            else ""
        )
        summary = (
            f"Check #{attempt_count}: no matching capacity yet "
            f"(closest: {top0['zone']} — {top0['consumption_path']}, score {top0['score']}, "
            f"${float(top0['est_hourly_usd']):.2f}/hr{spot_pct})."
        )
    else:
        summary = f"Check #{attempt_count}: no candidate zones returned for {mission['gpu_type']} ({mission.get('geo_constraint')})."

    update_fields: dict[str, Any] = {
        "attempt_count": attempt_count,
        "last_checked_at": now_dt.isoformat(),
        "next_check_at": next_dt.isoformat(),
        "last_summary": summary,
        "best_candidate": _compact_candidate(top0),
        "cooldown_zones": cooldowns,
        "lease_until": None,
        "lease_owner": None,
    }

    ai_advice: dict[str, Any] | None = None
    ai_notif: dict[str, Any] | None = None
    should_ai, ai_reason = should_trigger_ai_escalation(
        mission,
        all_options,
        now_dt,
        attempt_count=attempt_count,
    )
    if should_ai:
        hist_stats = (
            store.get_zone_capacity_history(str(mission["gpu_type"]))
            if hasattr(store, "get_zone_capacity_history")
            else []
        )
        ai_advice = generate_escalation_advice(
            mission={**mission, "attempt_count": attempt_count},
            all_options=all_options,
            calendar_windows=calendar_windows,
            trigger_reason=ai_reason,
            historical_stats=hist_stats,
        )
        if str(ai_advice.get("advisor_source") or "").startswith("vertex_ai:") and hasattr(store, "record_vertex_ai_usage"):
            store.record_vertex_ai_usage(str(ai_advice.get("advisor_source")), ai_reason)
        ai_headline, ai_summary, ai_facts, ai_steps = format_escalation_notification(mission, ai_advice)
        update_fields.update(
            {
                "last_ai_escalation_at": now_dt.isoformat(),
                "ai_escalation": ai_advice,
                "unread_alert": True,
                "unread_alert_summary": f"{ai_advice.get('headline', 'AI Pivot Advisory')} — {ai_advice.get('diagnosis', '')}",
                "last_notified_at": now_dt.isoformat(),
            }
        )
        store.add_mission_event(
            mission_id=mission_id,
            owner_email=owner,
            event_type="AI_ESCALATION",
            summary=ai_summary,
            details={
                "trigger_reason": ai_reason,
                "advisor_source": ai_advice.get("advisor_source"),
                "root_cause": ai_advice.get("root_cause"),
                "recommended_pivots": ai_advice.get("recommended_pivots", []),
            },
        )
        ai_notif = send_and_log_notification(
            store=store,
            owner_email=owner,
            to_email=notify_to,
            event_type="AI_ESCALATION",
            headline=ai_headline,
            summary=ai_summary,
            facts=ai_facts,
            next_steps=ai_steps,
            mission_id=mission_id,
        )

    updated = store.update_mission(mission_id, update_fields)
    if ai_advice:
        return {
            "mission_id": mission_id,
            "outcome": "AI_ESCALATION",
            "mission": updated,
            "ai_escalation": ai_advice,
            "notification": ai_notif,
        }
    return {"mission_id": mission_id, "outcome": "NO_MATCH", "mission": updated}


def analyze_mission_with_ai(
    store: Any,
    *,
    mission_id: str,
    owner_email: str,
    notify_channels: bool = False,
) -> dict[str, Any]:
    """
    On-demand Vertex AI Gemini pivot diagnosis for an existing background hunt mission.
    Probes live GCP telemetry and generates structured root-cause & fallback TPU/GPU/CPU pivots.
    """
    now_dt = _now_utc()
    mission = store.get_mission(mission_id=mission_id, owner_email=owner_email)
    if not mission:
        raise KeyError(f"Mission '{mission_id}' not found.")

    hunt = run_gpu_hunt(
        project_id=mission["project_id"],
        gpu_type=mission["gpu_type"],
        gpu_count=int(mission.get("gpu_count") or 1),
        consumption_model=mission.get("consumption_model") or "ANY",
        geo_constraint=mission.get("geo_constraint") or "GLOBAL",
        allow_fallback=True,
        gcs_bucket_region=mission.get("gcs_bucket_region"),
        include_capacity_advice=True,
        include_all_options=True,
    )
    all_options = hunt.get("all_options") or hunt.get("top_options") or []

    hist_stats = (
        store.get_zone_capacity_history(str(mission["gpu_type"]))
        if hasattr(store, "get_zone_capacity_history")
        else []
    )
    advice = generate_escalation_advice(
        mission=mission,
        all_options=all_options,
        calendar_windows=[],
        trigger_reason="on_demand",
        historical_stats=hist_stats,
    )
    if str(advice.get("advisor_source") or "").startswith("vertex_ai:") and hasattr(store, "record_vertex_ai_usage"):
        store.record_vertex_ai_usage(str(advice.get("advisor_source")), "on_demand")
    store.update_mission(
        mission_id,
        {
            "last_ai_escalation_at": now_dt.isoformat(),
            "ai_escalation": advice,
        },
    )
    store.add_mission_event(
        mission_id=mission_id,
        owner_email=owner_email,
        event_type="AI_ESCALATION",
        summary=str(advice.get("diagnosis") or ""),
        details={
            "trigger_reason": "on_demand",
            "advisor_source": advice.get("advisor_source"),
            "root_cause": advice.get("root_cause"),
            "recommended_pivots": advice.get("recommended_pivots", []),
        },
    )
    notif = None
    if notify_channels:
        ai_headline, ai_summary, ai_facts, ai_steps = format_escalation_notification(mission, advice)
        notif = send_and_log_notification(
            store=store,
            owner_email=owner_email,
            to_email=mission.get("notify_email") or owner_email,
            event_type="AI_ESCALATION",
            headline=ai_headline,
            summary=ai_summary,
            facts=ai_facts,
            next_steps=ai_steps,
            mission_id=mission_id,
        )
    return {
        "mission_id": mission_id,
        "ai_escalation": advice,
        "notification": notif,
    }


def run_worker_tick(
    store: Any,
    *,
    mission_id: str | None = None,
    owner_email: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    Main entrypoint invoked by Cloud Scheduler (/internal/worker/tick) every 5 minutes,
    or on-demand for a single mission via 'Run Check Now'.
    """
    tick_id = f"tick-{uuid.uuid4().hex[:8]}"
    now_dt = _now_utc()

    sync_summary = (
        {"checked": 0, "synced": 0, "provisioned": 0, "failed": 0, "failovers": 0}
        if mission_id
        else sync_all_provisioning_requests(store)
    )

    if mission_id:
        mission = store.get_mission(mission_id, owner_email=owner_email)
        if not mission:
            raise KeyError(f"Mission '{mission_id}' not found.")
        missions_to_check = [mission]
    else:
        missions_to_check = store.list_active_missions(limit=100)

    processed: list[dict[str, Any]] = []
    skipped = 0
    errors: list[dict[str, str]] = []

    for m in missions_to_check:
        mid = m["mission_id"]
        claimed = store.claim_mission_for_tick(mid, lease_owner=tick_id, force=force)
        if not claimed:
            skipped += 1
            continue
        try:
            res = evaluate_mission_once(store, claimed, now_dt=now_dt)
            processed.append({
                "mission_id": mid,
                "outcome": res.get("outcome"),
                "request_id": res.get("request_id"),
                "summary": (res.get("mission") or {}).get("last_summary", ""),
            })
        except Exception as exc:
            # Release lease so future ticks can retry cleanly
            poll_sec = int(claimed.get("poll_interval_seconds") or 300)
            store.update_mission(
                mid,
                {
                    "lease_until": None,
                    "lease_owner": None,
                    "next_check_at": (now_dt + timedelta(seconds=poll_sec)).isoformat(),
                    "last_checked_at": now_dt.isoformat(),
                    "last_summary": f"Probe error (will retry): {str(exc)[:200]}",
                },
            )
            errors.append({"mission_id": mid, "error": str(exc)})

    idle_alerts: list[dict[str, Any]] = []
    if not mission_id:
        try:
            idle_findings = detect_idle_provisioned_resources(store, now_dt=now_dt)
            for finding in idle_findings:
                f_owner = str(finding.get("owner_email") or "")
                f_req_id = str(finding.get("request_id") or "")
                if not f_owner:
                    continue
                util_pct = round(float(finding.get("avg_utilization") or 0.0) * 100.0, 1)
                est_hr = float(finding.get("est_hourly_usd") or 0.0)
                send_and_log_notification(
                    store=store,
                    owner_email=f_owner,
                    to_email=f_owner,
                    event_type="IDLE_ACCELERATOR",
                    headline=(
                        f"Idle Resource Alert: {finding.get('gcp_resource_name')} "
                        f"({util_pct}% util, ${est_hr:.2f}/hr)"
                    ),
                    summary=(
                        f"Your provisioned {finding.get('gpu_count')}x {finding.get('gpu_type')} VM "
                        f"'{finding.get('gcp_resource_name')}' in {finding.get('zone')} averaged {util_pct}% "
                        f"utilization over the last {finding.get('lookback_hours', 2)}h (~${est_hr * 24:.2f}/day burn)."
                    ),
                    facts=[
                        ("Resource", str(finding.get("gcp_resource_name"))),
                        ("Project / Zone", f"{finding.get('project_id')} / {finding.get('zone')}"),
                        ("Avg Utilization", f"{util_pct}% (threshold: {int(float(finding.get('threshold', 0.05)) * 100)}%)"),
                        ("Current Burn", f"${est_hr:.2f}/hr (~${est_hr * 24:.2f}/day)"),
                    ],
                    next_steps=[
                        "Tear down this VM in Capacity Hunter Dashboard -> Tab 1 ('Teardown GCP & Delete') if your job finished.",
                        "Or tell Antigravity/Claude: delete request " + f_req_id,
                    ],
                    request_id=f_req_id or None,
                )
                if f_req_id and hasattr(store, "update_request_status"):
                    try:
                        store.update_request_status(
                            f_req_id,
                            "PROVISIONED",
                            extra={"last_idle_alert_at": now_dt.isoformat()},
                            actor="idle_detector",
                            note=f"Idle alert dispatched ({util_pct}% avg utilization)",
                        )
                    except Exception:
                        pass
                idle_alerts.append(finding)
        except Exception:
            pass

    return {
        "tick_id": tick_id,
        "timestamp": now_dt.isoformat(),
        "provisioning_sync": sync_summary,
        "idle_alerts_sent": len(idle_alerts),
        "active_missions_seen": len(missions_to_check),
        "processed_count": len(processed),
        "skipped_count": skipped,
        "error_count": len(errors),
        "processed": processed,
        "errors": errors,
    }


def validate_mission_spec(
    *,
    gpu_type: str,
    gpu_count: int,
    resource_kind: str,
    provisioning_model: str | None,
    action_mode: str,
    max_hourly_usd: float | None,
    duration_days: int,
) -> dict[str, Any]:
    """Validates mission parameters upfront before persisting to Firestore."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'. Supported: {', '.join(GPU_CATALOG.keys())}")
    shape = resolve_machine_shape(spec, gpu_count)
    kind = resource_kind.upper()
    if kind == "VM_INSTANCE" and shape.vm_count > 1:
        raise ValueError(
            f"A single {spec.display_name} VM supports at most {shape.gpus_per_vm} GPUs ({shape.machine_type}). "
            f"Requested {gpu_count} GPUs requires {shape.vm_count} nodes — use resource_kind='RESERVATION' "
            f"or request <= {shape.gpus_per_vm} GPUs."
        )
    if kind == "RESERVATION" and provisioning_model and provisioning_model.upper() != "ON_DEMAND":
        raise ValueError("Compute Engine Reservations only support provisioning_model='ON_DEMAND'.")
    if not (1 <= duration_days <= 30):
        raise ValueError("duration_days must be between 1 and 30 days.")

    mode = action_mode.upper()
    if mode == "AUTO_PROVISION":
        if not _is_live_provisioning_enabled():
            raise ValueError(
                "AUTO_PROVISION requires Live Provisioning enabled on this server (ENABLE_LIVE_PROVISIONING=true). "
                "Use action_mode='NOTIFY_AND_PROPOSE' ($0 spend) or redeploy with --live-provisioning."
            )
        if max_hourly_usd is None or float(max_hourly_usd) <= 0:
            raise ValueError(
                "AUTO_PROVISION requires an explicit positive max_hourly_usd budget cap (e.g., max_hourly_usd=35.0)."
            )

    est_od = round(spec.hourly_ondemand_usd * shape.total_gpus, 2)
    est_spot = round(spec.hourly_spot_usd * shape.total_gpus, 2)
    return {
        "spec": spec,
        "shape": shape,
        "est_ondemand_hourly_usd": est_od,
        "est_spot_hourly_usd": est_spot,
    }
