"""
Enterprise Governance, 4-Role RBAC (4-Eyes Separation of Duties), Org-Wide FinOps
Spend Caps, Idle Accelerator Detection, Provisioning Profiles (Shared VPC / CMEK /
No-External-IP / GKE / Future Reservations), and Historical Capacity Memory.
"""

from datetime import datetime, timedelta, timezone
import os
from typing import Any
import uuid

import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
import httpx

from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape

VALID_ROLES = ("VIEWER", "REQUESTER", "APPROVER", "ADMIN")
ESTIMATED_USD_PER_VERTEX_ESCALATION = 0.0012


def _env_float(name: str, default: float = 0.0) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def get_org_max_hourly_usd() -> float:
    """Global hourly burn cap across all active PROVISIONING/PROVISIONED resources (0 = disabled)."""
    return _env_float("ORG_MAX_HOURLY_USD", 0.0)


def get_peer_approval_threshold_usd() -> float:
    """Hourly USD threshold above which 4-eyes peer approval is required (0 = disabled)."""
    return _env_float("REQUIRE_PEER_APPROVAL_ABOVE_USD", 0.0)


def get_user_role(email: str) -> str:
    """
    Returns effective RBAC role for an email: VIEWER | REQUESTER | APPROVER | ADMIN.
    Backwards-compatible defaults: admins -> ADMIN; other authorized users -> APPROVER
    unless explicitly assigned VIEWER or REQUESTER in Firestore app_config/authorized_users.user_roles.
    """
    from gpu_hunter_mcp.oauth_provider import _get_allowed_users_overrides, is_admin_email

    norm = (email or "").strip().lower()
    if not norm:
        return "VIEWER"
    overrides = _get_allowed_users_overrides()
    roles_map = overrides.get("user_roles") or {}
    explicit = str(roles_map.get(norm) or "").strip().upper()
    if explicit in VALID_ROLES:
        return explicit
    if is_admin_email(norm):
        return "ADMIN"
    return "APPROVER"


def check_propose_allowed(email: str) -> tuple[bool, str]:
    role = get_user_role(email)
    if role == "VIEWER":
        return False, f"User '{email}' has role VIEWER (read-only) and cannot create proposals or background hunts."
    return True, role


def compute_org_active_hourly_burn(store: Any) -> dict[str, Any]:
    """Sums est_hourly_usd across all active PROVISIONING and PROVISIONED requests."""
    if not hasattr(store, "list_requests"):
        return {"active_hourly_usd": 0.0, "active_resource_count": 0}
    try:
        all_reqs = store.list_requests(owner_email=None, limit=500)
    except Exception:
        return {"active_hourly_usd": 0.0, "active_resource_count": 0}
    total = 0.0
    count = 0
    for r in all_reqs:
        if str(r.get("status") or "").upper() in ("PROVISIONING", "PROVISIONED"):
            total += float(r.get("est_hourly_usd") or 0.0)
            count += 1
    return {"active_hourly_usd": round(total, 2), "active_resource_count": count}


def check_approval_guardrails(
    store: Any,
    request_doc: dict[str, Any],
    approver_email: str,
) -> tuple[bool, str]:
    """
    Enforces Enterprise RBAC (4-Role + 4-Eyes Separation of Duties) and Org-Wide Hourly Burn Caps
    before any live billable GCP provisioning executes.
    """
    approver = (approver_email or "").strip().lower()
    owner = str(request_doc.get("owner_email") or "").strip().lower()
    est_hourly = float(request_doc.get("est_hourly_usd") or 0.0)

    role = get_user_role(approver)
    if role not in ("APPROVER", "ADMIN"):
        return (
            False,
            f"RBAC denied: user '{approver}' has role '{role}'. Role APPROVER or ADMIN is required to approve live spend.",
        )

    peer_threshold = get_peer_approval_threshold_usd()
    if peer_threshold > 0 and est_hourly > peer_threshold and approver == owner:
        return (
            False,
            f"4-Eyes Separation of Duties required: this proposal (${est_hourly:.2f}/hr) exceeds the "
            f"self-approval threshold (${peer_threshold:.2f}/hr). Another team APPROVER or ADMIN must approve it.",
        )

    org_cap = get_org_max_hourly_usd()
    if org_cap > 0:
        burn = compute_org_active_hourly_burn(store)
        projected = round(burn["active_hourly_usd"] + est_hourly, 2)
        if projected > org_cap:
            return (
                False,
                f"Org FinOps burn cap exceeded: active spend (${burn['active_hourly_usd']:.2f}/hr) + "
                f"proposal (${est_hourly:.2f}/hr) = ${projected:.2f}/hr > ORG_MAX_HOURLY_USD (${org_cap:.2f}/hr). "
                "Tear down idle resources or ask an Admin to raise the cap.",
            )

    return True, "ok"


# ---------------------------------------------------------------------------
# Enterprise Provisioning Profiles (Shared VPC, No-External-IP, CMEK, DLVM, GKE, Future Reservations)
# ---------------------------------------------------------------------------


def get_provisioning_profile(project_id: str = "") -> dict[str, Any]:
    """Loads enterprise VM/TPU provisioning guardrails from environment configuration."""
    raw_labels = os.getenv("FINOPS_REQUIRED_LABELS", "").strip()
    labels: dict[str, str] = {}
    for pair in raw_labels.split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            k_clean = k.strip().lower().replace(" ", "-")
            v_clean = v.strip().lower().replace(" ", "-")
            if k_clean and v_clean:
                labels[k_clean] = v_clean

    max_ttl_hours = int(_env_float("DEFAULT_MAX_RUN_DURATION_HOURS", 0.0))
    return {
        "project_id": project_id,
        "shared_vpc_subnet": os.getenv("SHARED_VPC_SUBNET", "").strip(),
        "disable_external_ip": _env_bool("DISABLE_EXTERNAL_IP", False),
        "default_vm_image": os.getenv(
            "DEFAULT_VM_IMAGE",
            "projects/debian-cloud/global/images/family/debian-12",
        ).strip(),
        "vm_service_account": os.getenv("VM_SERVICE_ACCOUNT", "").strip(),
        "vm_kms_key_name": os.getenv("VM_KMS_KEY_NAME", "").strip(),
        "finops_labels": labels,
        "default_max_run_duration_hours": max_ttl_hours,
    }


def build_gke_node_pool_payload(
    project_id: str,
    zone: str,
    gpu_type: str,
    gpu_count: int,
    provisioning_model: str = "DWS_FLEX_START",
    cluster_name: str = "ai-cluster",
    node_pool_name: str | None = None,
) -> dict[str, Any]:
    """Builds a GKE Container API v1 NodePool spec for GPU, Cloud TPU, or High-Mem CPU workloads."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")
    shape = resolve_machine_shape(spec, gpu_count)
    short = gpu_type.replace("nvidia-", "").replace("tesla-", "")[:10]
    name = node_pool_name or f"ch-pool-{short}-{uuid.uuid4().hex[:5]}"

    node_config: dict[str, Any] = {
        "machineType": shape.machine_type,
        "labels": {"managed-by": "capacity-hunter-mcp", "provisioning-model": provisioning_model.lower()},
    }
    if provisioning_model == "SPOT":
        node_config["spot"] = True
    elif provisioning_model == "DWS_FLEX_START":
        node_config["flexStart"] = True
        node_config["maxRunDuration"] = f"{7 * 24 * 3600}s"

    if shape.attach_guest_accelerators:
        node_config["accelerators"] = [
            {"acceleratorType": gpu_type, "acceleratorCount": str(shape.gpus_per_vm)}
        ]

    payload: dict[str, Any] = {
        "name": name,
        "zone": zone,
        "cluster_name": cluster_name,
        "parent": f"projects/{project_id}/locations/{zone}/clusters/{cluster_name}",
        "nodePool": {
            "name": name,
            "initialNodeCount": shape.vm_count,
            "locations": [zone],
            "config": node_config,
            "management": {"autoRepair": True, "autoUpgrade": True},
        },
    }
    if spec.resource_category == "TPU" and shape.tpu_topology:
        payload["nodePool"]["placementPolicy"] = {
            "type": "COMPACT",
            "tpuTopology": shape.tpu_topology,
        }
    return payload


def build_future_reservation_payload(
    project_id: str,
    zone: str,
    gpu_type: str,
    gpu_count: int,
    duration_days: int = 7,
    start_delay_hours: int = 24,
    reservation_name: str | None = None,
) -> dict[str, Any]:
    """Builds a Compute Engine Future Reservation (Calendar Mode) payload."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")
    shape = resolve_machine_shape(spec, gpu_count)
    short = gpu_type.replace("nvidia-", "").replace("tesla-", "")[:10]
    name = reservation_name or f"ch-futres-{short}-{uuid.uuid4().hex[:6]}"
    now = datetime.now(timezone.utc)
    start_dt = (now + timedelta(hours=max(1, start_delay_hours))).replace(minute=0, second=0, microsecond=0)
    end_dt = start_dt + timedelta(days=max(1, min(90, duration_days)))

    instance_props: dict[str, Any] = {"machineType": shape.machine_type}
    if shape.attach_guest_accelerators:
        instance_props["guestAccelerators"] = [
            {"acceleratorType": gpu_type, "acceleratorCount": shape.gpus_per_vm}
        ]
    return {
        "name": name,
        "zone": zone,
        "project_id": project_id,
        "planningStatus": "SUBMITTED",
        "timeWindow": {
            "startTime": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endTime": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "specificSkuProperties": {
            "totalCount": str(shape.vm_count),
            "instanceProperties": instance_props,
        },
    }


# ---------------------------------------------------------------------------
# Idle Accelerator Auto-Reaper / Detector (Cloud Monitoring API)
# ---------------------------------------------------------------------------


def _query_instance_avg_utilization(project_id: str, instance_name: str, lookback_minutes: int = 120) -> float | None:
    """Queries Cloud Monitoring REST API for average CPU utilization of a VM over the lookback window."""
    try:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/monitoring.read"])
        if not creds.valid or not creds.token:
            creds.refresh(GoogleAuthRequest())
        token = str(creds.token) if creds.token else ""
    except Exception:
        return None
    if not token:
        return None

    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=lookback_minutes)
    url = f"https://monitoring.googleapis.com/v3/projects/{project_id}/timeSeries"
    params = {
        "filter": (
            'metric.type="compute.googleapis.com/instance/cpu/utilization" '
            f'AND metadata.system_labels.name="{instance_name}"'
        ),
        "interval.startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval.endTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        resp = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=8.0)
        if resp.status_code != 200:
            return None
        series = resp.json().get("timeSeries") or []
        vals: list[float] = []
        for s in series:
            for pt in s.get("points") or []:
                dv = (pt.get("value") or {}).get("doubleValue")
                if dv is not None:
                    vals.append(float(dv))
        return round(sum(vals) / len(vals), 4) if vals else None
    except Exception:
        return None


def detect_idle_provisioned_resources(
    store: Any,
    *,
    now_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Scans PROVISIONED VM_INSTANCE resources older than IDLE_ALERT_MIN_AGE_HOURS (default 2h)
    and flags any whose Cloud Monitoring utilization is below IDLE_UTILIZATION_THRESHOLD (default 5%).
    """
    if not _env_bool("ENABLE_IDLE_DETECTOR", True):
        return []
    now_dt = now_dt or datetime.now(timezone.utc)
    min_age_hours = max(0.5, _env_float("IDLE_ALERT_MIN_AGE_HOURS", 2.0))
    threshold = max(0.01, _env_float("IDLE_UTILIZATION_THRESHOLD", 0.05))
    cooldown_hours = max(1.0, _env_float("IDLE_ALERT_COOLDOWN_HOURS", 6.0))

    if not hasattr(store, "list_requests"):
        return []
    try:
        reqs = store.list_requests(owner_email=None, limit=200)
    except Exception:
        return []

    findings: list[dict[str, Any]] = []
    for req in reqs:
        if str(req.get("status") or "").upper() != "PROVISIONED":
            continue
        if str(req.get("resource_kind") or "VM_INSTANCE") != "VM_INSTANCE":
            continue
        name = str(req.get("gcp_resource_name") or "").strip()
        proj = str(req.get("project_id") or "").strip()
        if not (name and proj):
            continue

        # Check minimum age before alerting
        updated_raw = req.get("updated_at") or req.get("created_at")
        if updated_raw:
            try:
                upd_dt = datetime.fromisoformat(str(updated_raw).replace("Z", "+00:00"))
                if upd_dt.tzinfo is None:
                    upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                if (now_dt - upd_dt) < timedelta(hours=min_age_hours):
                    continue
            except Exception:
                pass

        # Cooldown check
        last_idle = req.get("last_idle_alert_at")
        if last_idle:
            try:
                li_dt = datetime.fromisoformat(str(last_idle).replace("Z", "+00:00"))
                if li_dt.tzinfo is None:
                    li_dt = li_dt.replace(tzinfo=timezone.utc)
                if (now_dt - li_dt) < timedelta(hours=cooldown_hours):
                    continue
            except Exception:
                pass

        avg_util = _query_instance_avg_utilization(proj, name, lookback_minutes=int(min_age_hours * 60))
        if avg_util is not None and avg_util < threshold:
            findings.append(
                {
                    "request_id": req.get("request_id"),
                    "owner_email": req.get("owner_email"),
                    "project_id": proj,
                    "zone": req.get("zone"),
                    "gcp_resource_name": name,
                    "gpu_type": req.get("gpu_type"),
                    "gpu_count": req.get("gpu_count"),
                    "est_hourly_usd": float(req.get("est_hourly_usd") or 0.0),
                    "avg_utilization": avg_util,
                    "threshold": threshold,
                    "lookback_hours": min_age_hours,
                }
            )
    return findings
