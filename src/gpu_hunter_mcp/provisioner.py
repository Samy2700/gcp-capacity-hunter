from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any, Literal, Optional
import uuid

from google.api_core.exceptions import GoogleAPIError, NotFound
import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.cloud import compute_v1
import httpx

from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape
from gpu_hunter_mcp.gcp_collector import run_gpu_hunt
from gpu_hunter_mcp.governance import (
    build_future_reservation_payload,
    build_gke_node_pool_payload,
    get_provisioning_profile,
)
from gpu_hunter_mcp.pricing import estimate_hourly_cost


def resolve_network_interface(project_id: str, region: str) -> dict[str, str]:
    """Auto-discovers a valid subnetwork (or auto-mode VPC) in the target project & region."""
    try:
        subnets = list(compute_v1.SubnetworksClient().list(project=project_id, region=region))
        if subnets:
            sub = subnets[0]
            return {"subnetwork": sub.self_link}
        networks = list(compute_v1.NetworksClient().list(project=project_id))
        if networks:
            return {"network": networks[0].self_link}
    except GoogleAPIError:
        pass
    return {"network": "global/networks/default"}


def build_instance_payload(
    project_id: str,
    zone: str,
    gpu_type: str,
    gpu_count: int,
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"] = "DWS_FLEX_START",
    instance_name: Optional[str] = None,
    network_interface: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Builds an accurately sized Compute Engine Instance spec for ON_DEMAND, SPOT, or DWS_FLEX_START."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")

    shape = resolve_machine_shape(spec, gpu_count)
    if shape.vm_count > 1:
        raise ValueError(
            f"A single {spec.display_name} VM supports at most {shape.gpus_per_vm} GPUs ({shape.machine_type}). "
            f"Requested {gpu_count} GPUs requires {shape.vm_count} nodes — use resource_kind='RESERVATION' "
            f"for multi-node capacity or request <= {shape.gpus_per_vm} GPUs for a single VM."
        )

    short_gpu = gpu_type.replace("nvidia-", "").replace("tesla-", "")[:10]
    name = instance_name or f"gpu-hunter-{short_gpu}-{uuid.uuid4().hex[:6]}"

    if spec.resource_category == "CPU_MEM" and provisioning_model == "ON_DEMAND":
        scheduling: dict[str, Any] = {
            "on_host_maintenance": "MIGRATE",
            "automatic_restart": True,
            "provisioning_model": "STANDARD",
        }
    else:
        scheduling = {
            "on_host_maintenance": "TERMINATE",
            "automatic_restart": False,
        }
        if provisioning_model == "SPOT":
            scheduling["provisioning_model"] = "SPOT"
            scheduling["instance_termination_action"] = "STOP"
        elif provisioning_model == "DWS_FLEX_START":
            scheduling["provisioning_model"] = "FLEX_START"
            scheduling["max_run_duration"] = {"seconds": 7 * 24 * 3600}
        else:
            scheduling["provisioning_model"] = "STANDARD"

    profile = get_provisioning_profile(project_id)
    effective_net = network_interface
    if not effective_net:
        if profile["shared_vpc_subnet"]:
            effective_net = {"subnetwork": profile["shared_vpc_subnet"]}
        else:
            effective_net = {"network": "global/networks/default"}
    if not profile["disable_external_ip"] and "access_configs" not in effective_net:
        # Leave default internal-only when disable_external_ip=true; otherwise let VPC default apply
        pass

    if profile["default_max_run_duration_hours"] > 0 and "max_run_duration" not in scheduling:
        scheduling["max_run_duration"] = {"seconds": int(profile["default_max_run_duration_hours"] * 3600)}

    boot_disk: dict[str, Any] = {
        "boot": True,
        "auto_delete": True,
        "initialize_params": {
            "source_image": profile["default_vm_image"],
            "disk_size_gb": 100,
        },
    }
    if profile["vm_kms_key_name"]:
        boot_disk["disk_encryption_key"] = {"kms_key_name": profile["vm_kms_key_name"]}

    labels = {
        "managed-by": "capacity-hunter-mcp",
        "provisioning-model": provisioning_model.lower(),
        **profile["finops_labels"],
    }

    payload: dict[str, Any] = {
        "name": name,
        "machine_type": f"zones/{zone}/machineTypes/{shape.machine_type}",
        "disks": [boot_disk],
        "network_interfaces": [effective_net],
        "scheduling": scheduling,
        "shielded_instance_config": {
            "enable_secure_boot": True,
            "enable_vtpm": True,
            "enable_integrity_monitoring": True,
        },
        "labels": labels,
    }
    if profile["vm_service_account"]:
        payload["service_accounts"] = [
            {
                "email": profile["vm_service_account"],
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
            }
        ]

    if shape.attach_guest_accelerators:
        payload["guest_accelerators"] = [
            {
                "accelerator_type": f"zones/{zone}/acceleratorTypes/{gpu_type}",
                "accelerator_count": shape.gpus_per_vm,
            }
        ]

    return payload


def build_reservation_payload(
    zone: str,
    gpu_type: str,
    gpu_count: int,
    reservation_name: Optional[str] = None,
) -> dict[str, Any]:
    """Builds an accurately sized Compute Engine On-Demand Reservation spec."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")

    shape = resolve_machine_shape(spec, gpu_count)
    short_gpu = gpu_type.replace("nvidia-", "").replace("tesla-", "")[:10]
    name = reservation_name or f"gpu-res-{short_gpu}-{uuid.uuid4().hex[:6]}"

    instance_props: dict[str, Any] = {
        "machine_type": shape.machine_type,
    }
    if shape.attach_guest_accelerators:
        instance_props["guest_accelerators"] = [
            {
                "accelerator_type": gpu_type,
                "accelerator_count": shape.gpus_per_vm,
            }
        ]

    return {
        "name": name,
        "zone": zone,
        "specific_reservation_required": True,
        "specific_reservation": {
            "count": shape.vm_count,
            "instance_properties": instance_props,
        },
    }


def build_tpu_queued_resource_payload(
    project_id: str,
    zone: str,
    tpu_type: str,
    chip_count: int,
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"] = "DWS_FLEX_START",
    queued_resource_name: Optional[str] = None,
) -> dict[str, Any]:
    """Builds a Cloud TPU v2 QueuedResource payload for v5e, v5p, or v6e Trillium."""
    spec = GPU_CATALOG.get(tpu_type)
    if not spec or spec.resource_category != "TPU":
        raise ValueError(f"Unsupported Cloud TPU type '{tpu_type}'.")
    shape = resolve_machine_shape(spec, chip_count)
    short = tpu_type.replace("tpu-", "")[:10]
    qr_name = queued_resource_name or f"tpu-hunter-{short}-{uuid.uuid4().hex[:6]}"
    node_spec: dict[str, Any] = {
        "parent": f"projects/{project_id}/locations/{zone}",
        "nodeId": f"{qr_name}-node",
        "node": {
            "acceleratorType": shape.machine_type,
            "runtimeVersion": spec.tpu_runtime_version,
            "networkConfig": {"enableExternalIps": False},
            "labels": {"managed-by": "capacity-hunter-mcp", "provisioning-model": provisioning_model.lower()},
        },
    }
    payload: dict[str, Any] = {
        "name": qr_name,
        "zone": zone,
        "tpu": {"nodeSpec": [node_spec]},
    }
    if provisioning_model == "SPOT":
        payload["spot"] = {}
    elif provisioning_model == "DWS_FLEX_START":
        payload["provisioningModel"] = "FLEX_START"
        payload["queueingPolicy"] = {"validUntilDuration": f"{7 * 24 * 3600}s"}
    else:
        payload["guaranteed"] = {}
    return payload


def _get_cloud_platform_token() -> str:
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not creds.valid or not creds.token:
        creds.refresh(GoogleAuthRequest())
    if not creds.token:
        raise RuntimeError("Could not obtain GCP access token for Cloud TPU API.")
    return str(creds.token)


def build_provisioning_proposal(
    project_id: str,
    zone: str,
    gpu_type: str,
    gpu_count: int,
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"],
    resource_kind: Literal["VM_INSTANCE", "RESERVATION", "TPU_QUEUED_RESOURCE", "GKE_NODE_POOL", "FUTURE_RESERVATION"],
    owner_email: str,
    cluster_name: str = "ai-cluster",
) -> dict[str, Any]:
    """
    Validates quota & zone support and constructs an immutable AWAITING_APPROVAL proposal.
    Supports NVIDIA GPUs, Cloud TPUs (QueuedResource), Large CPU/RAM VMs, GKE Node Pools,
    and Future Reservations, with full Cloud Billing SKU cost breakdown (Accelerator + vCPU + RAM).
    """
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")

    effective_kind: str = resource_kind
    if spec.resource_category == "TPU" and resource_kind not in ("GKE_NODE_POOL", "FUTURE_RESERVATION"):
        effective_kind = "TPU_QUEUED_RESOURCE"
    elif resource_kind == "RESERVATION" and provisioning_model != "ON_DEMAND":
        raise ValueError(
            "Compute Engine Reservations only support provisioning_model='ON_DEMAND'. "
            "Use resource_kind='VM_INSTANCE' for SPOT or DWS_FLEX_START."
        )

    shape = resolve_machine_shape(spec, gpu_count)
    region = zone.rsplit("-", 1)[0]
    if effective_kind == "GKE_NODE_POOL":
        gcp_payload = build_gke_node_pool_payload(
            project_id=project_id,
            zone=zone,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            provisioning_model=provisioning_model,
            cluster_name=cluster_name,
        )
    elif effective_kind == "FUTURE_RESERVATION":
        gcp_payload = build_future_reservation_payload(
            project_id=project_id,
            zone=zone,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
        )
    elif effective_kind == "TPU_QUEUED_RESOURCE":
        gcp_payload = build_tpu_queued_resource_payload(
            project_id=project_id,
            zone=zone,
            tpu_type=gpu_type,
            chip_count=gpu_count,
            provisioning_model=provisioning_model,
        )
    elif effective_kind == "RESERVATION":
        gcp_payload = build_reservation_payload(zone=zone, gpu_type=gpu_type, gpu_count=gpu_count)
    else:
        profile = get_provisioning_profile(project_id)
        net_iface = (
            {"subnetwork": profile["shared_vpc_subnet"]}
            if profile["shared_vpc_subnet"]
            else resolve_network_interface(project_id=project_id, region=region)
        )
        gcp_payload = build_instance_payload(
            project_id=project_id,
            zone=zone,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            provisioning_model=provisioning_model,
            network_interface=net_iface,
        )

    cost_breakdown = estimate_hourly_cost(
        spec,
        shape,
        region=region,
        consumption_model=provisioning_model,
    )
    est_hourly = cost_breakdown["total_hourly_usd"]

    # Read-only quota & zone check across ALL candidate zones (not truncated to top 12)
    hunt = run_gpu_hunt(
        project_id=project_id,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        consumption_model=provisioning_model,
        geo_constraint="GLOBAL",
        allow_fallback=False,
        include_capacity_advice=False,
        include_all_options=True,
    )
    all_opts = hunt.get("all_options") or hunt.get("top_options", [])
    matching = [o for o in all_opts if o["zone"] == zone]
    zone_check = matching[0] if matching else None

    return {
        "owner_email": owner_email.strip().lower(),
        "status": "AWAITING_APPROVAL",
        "project_id": project_id,
        "region": region,
        "zone": zone,
        "gpu_type": gpu_type,
        "resource_category": spec.resource_category,
        "gpu_count": shape.total_gpus,
        "requested_gpu_count": gpu_count,
        "gpus_per_vm": shape.gpus_per_vm,
        "vm_count": shape.vm_count,
        "machine_type": shape.machine_type,
        "tpu_topology": shape.tpu_topology,
        "sizing_note": shape.sizing_note,
        "provisioning_model": provisioning_model,
        "resource_kind": effective_kind,
        "gcp_resource_name": gcp_payload["name"],
        "est_hourly_usd": est_hourly,
        "cost_breakdown": cost_breakdown,
        "zone_check": zone_check,
        "gcp_payload": gcp_payload,
    }


def execute_gcp_provisioning(
    doc: dict[str, Any],
    wait_timeout_seconds: int = 90,
) -> dict[str, Any]:
    """
    Executes the immutable gcp_payload locked inside an approved Firestore request and waits
    for the Compute Engine zone operation to complete so stockout/quota failures are accurately caught.
    """
    project_id = doc["project_id"]
    zone = doc["zone"]
    kind = doc["resource_kind"]
    payload = doc["gcp_payload"]

    try:
        if kind == "GKE_NODE_POOL":
            token = _get_cloud_platform_token()
            parent = payload["parent"]
            url = f"https://container.googleapis.com/v1/{parent}/nodePools"
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"nodePool": payload["nodePool"]},
                timeout=30.0,
            )
            if resp.status_code >= 400:
                return {"ok": False, "status": "FAILED", "error": f"GKE API HTTP {resp.status_code}: {resp.text[:300]}"}
            op_data = resp.json()
            return {
                "ok": True,
                "status": "PROVISIONING",
                "pending": True,
                "operation_name": str(op_data.get("name") or payload["name"]),
                "gcp_resource_name": payload["name"],
                "resource_kind": kind,
                "message": f"GKE NodePool '{payload['name']}' creation submitted in {zone}.",
            }
        if kind == "FUTURE_RESERVATION":
            token = _get_cloud_platform_token()
            fr_body = {k: v for k, v in payload.items() if k not in ("zone", "project_id")}
            url = f"https://compute.googleapis.com/compute/beta/projects/{project_id}/zones/{zone}/futureReservations"
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=fr_body,
                timeout=30.0,
            )
            if resp.status_code >= 400:
                return {"ok": False, "status": "FAILED", "error": f"Future Reservation API HTTP {resp.status_code}: {resp.text[:300]}"}
            op_data = resp.json()
            return {
                "ok": True,
                "status": "PROVISIONING",
                "pending": True,
                "operation_name": str(op_data.get("name") or payload["name"]),
                "gcp_resource_name": payload["name"],
                "resource_kind": kind,
                "message": f"Future Reservation '{payload['name']}' submitted in {zone}.",
            }
        if kind == "TPU_QUEUED_RESOURCE":
            token = _get_cloud_platform_token()
            qr_id = payload["name"]
            tpu_body = {k: v for k, v in payload.items() if k not in ("name", "zone")}
            url = (
                f"https://tpu.googleapis.com/v2/projects/{project_id}/locations/{zone}"
                f"/queuedResources?queuedResourceId={qr_id}"
            )
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=tpu_body,
                timeout=30.0,
            )
            if resp.status_code >= 400:
                return {"ok": False, "status": "FAILED", "error": f"Cloud TPU API HTTP {resp.status_code}: {resp.text[:300]}"}
            op_data = resp.json()
            return {
                "ok": True,
                "status": "PROVISIONING",
                "pending": True,
                "operation_name": str(op_data.get("name") or qr_id),
                "gcp_resource_name": qr_id,
                "resource_kind": kind,
                "message": f"Cloud TPU QueuedResource '{qr_id}' submitted in {zone}. Status will auto-sync as capacity is allocated.",
            }
        if kind == "RESERVATION":
            client = compute_v1.ReservationsClient()
            op = client.insert(
                project=project_id,
                zone=zone,
                reservation_resource=compute_v1.Reservation(payload),
            )
        else:
            client = compute_v1.InstancesClient()
            op = client.insert(
                project=project_id,
                zone=zone,
                instance_resource=compute_v1.Instance(payload),
            )

        if hasattr(op, "result"):
            try:
                op.result(timeout=wait_timeout_seconds)
            except (TimeoutError, FuturesTimeoutError):
                return {
                    "ok": True,
                    "status": "PROVISIONING",
                    "pending": True,
                    "operation_name": op.name,
                    "gcp_resource_name": payload["name"],
                    "resource_kind": kind,
                    "message": (
                        f"GCP accepted operation '{op.name}' but it did not complete within {wait_timeout_seconds}s. "
                        "Status remains PROVISIONING; check GCP Console or use delete_gpu_request to cancel/clean up."
                    ),
                }

        return {
            "ok": True,
            "status": "PROVISIONED",
            "pending": False,
            "operation_name": op.name,
            "gcp_resource_name": payload["name"],
            "resource_kind": kind,
        }
    except GoogleAPIError as exc:
        return {
            "ok": False,
            "status": "FAILED",
            "error": str(exc),
        }


def delete_gcp_resource(doc: dict[str, Any], wait_timeout_seconds: int = 60) -> dict[str, Any]:
    """Deletes a live provisioned (or still-provisioning) GCP VM or Reservation before removing Firestore."""
    status = doc.get("status")
    if status not in ("PROVISIONED", "PROVISIONING"):
        return {"gcp_deleted": False, "reason": f"No live GCP resource to tear down (status={status})."}

    project_id = doc["project_id"]
    zone = doc["zone"]
    kind = doc.get("resource_kind", "VM_INSTANCE")
    name = doc.get("gcp_resource_name")
    if not name:
        return {"gcp_deleted": False, "reason": "Missing gcp_resource_name."}

    try:
        if kind == "GKE_NODE_POOL":
            token = _get_cloud_platform_token()
            parent = payload["parent"]
            url = f"https://container.googleapis.com/v1/{parent}/nodePools"
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"nodePool": payload["nodePool"]},
                timeout=30.0,
            )
            if resp.status_code >= 400:
                return {"ok": False, "status": "FAILED", "error": f"GKE API HTTP {resp.status_code}: {resp.text[:300]}"}
            op_data = resp.json()
            return {
                "ok": True,
                "status": "PROVISIONING",
                "pending": True,
                "operation_name": str(op_data.get("name") or payload["name"]),
                "gcp_resource_name": payload["name"],
                "resource_kind": kind,
                "message": f"GKE NodePool '{payload['name']}' creation submitted in {zone}.",
            }
        if kind == "FUTURE_RESERVATION":
            token = _get_cloud_platform_token()
            fr_body = {k: v for k, v in payload.items() if k not in ("zone", "project_id")}
            url = f"https://compute.googleapis.com/compute/beta/projects/{project_id}/zones/{zone}/futureReservations"
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=fr_body,
                timeout=30.0,
            )
            if resp.status_code >= 400:
                return {"ok": False, "status": "FAILED", "error": f"Future Reservation API HTTP {resp.status_code}: {resp.text[:300]}"}
            op_data = resp.json()
            return {
                "ok": True,
                "status": "PROVISIONING",
                "pending": True,
                "operation_name": str(op_data.get("name") or payload["name"]),
                "gcp_resource_name": payload["name"],
                "resource_kind": kind,
                "message": f"Future Reservation '{payload['name']}' submitted in {zone}.",
            }
        if kind == "TPU_QUEUED_RESOURCE":
            token = _get_cloud_platform_token()
            url = f"https://tpu.googleapis.com/v2/projects/{project_id}/locations/{zone}/queuedResources/{name}?force=true"
            resp = httpx.delete(url, headers={"Authorization": f"Bearer {token}"}, timeout=30.0)
            if resp.status_code == 404:
                return {"gcp_deleted": True, "reason": f"TPU QueuedResource '{name}' was already deleted in GCP."}
            if resp.status_code >= 400:
                raise RuntimeError(f"Failed to delete Cloud TPU QueuedResource '{name}': HTTP {resp.status_code} {resp.text[:250]}")
            return {"gcp_deleted": True, "gcp_resource_name": name, "resource_kind": kind}
        if kind == "RESERVATION":
            op = compute_v1.ReservationsClient().delete(project=project_id, zone=zone, reservation=name)
        else:
            op = compute_v1.InstancesClient().delete(project=project_id, zone=zone, instance=name)
        if hasattr(op, "result"):
            try:
                op.result(timeout=wait_timeout_seconds)
            except (TimeoutError, FuturesTimeoutError):
                pass
        return {"gcp_deleted": True, "operation_name": op.name, "gcp_resource_name": name, "resource_kind": kind}
    except NotFound:
        return {"gcp_deleted": True, "reason": f"{kind} '{name}' was already deleted in GCP."}
    except GoogleAPIError as exc:
        raise RuntimeError(f"Failed to delete GCP {kind} '{name}' in {zone}: {exc}") from exc


def sync_gcp_operation_status(doc: dict[str, Any]) -> dict[str, Any]:
    """Checks a PROVISIONING request's Compute Engine zone operation or resource state to update Firestore."""
    status = str(doc.get("status") or "")
    if status != "PROVISIONING":
        return {"updated": False, "status": status, "note": f"Request status is '{status}' (not PROVISIONING)."}

    project_id = doc["project_id"]
    zone = doc["zone"]
    op_name = str(doc.get("operation_name") or "").strip()
    kind = doc.get("resource_kind", "VM_INSTANCE")
    name = str(doc.get("gcp_resource_name") or "").strip()

    if kind == "TPU_QUEUED_RESOURCE" and name:
        try:
            token = _get_cloud_platform_token()
            url = f"https://tpu.googleapis.com/v2/projects/{project_id}/locations/{zone}/queuedResources/{name}"
            resp = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=20.0)
            if resp.status_code == 404:
                return {"updated": False, "status": "PROVISIONING", "operation_note": f"TPU QueuedResource '{name}' not found in {zone}."}
            if resp.status_code >= 400:
                return {"updated": False, "status": "PROVISIONING", "operation_note": f"Cloud TPU API HTTP {resp.status_code}"}
            qr = resp.json()
            state = str((qr.get("state") or {}).get("state") or "").upper()
            if state == "ACTIVE":
                return {"updated": True, "status": "PROVISIONED", "operation_note": f"Cloud TPU QueuedResource '{name}' is ACTIVE."}
            if state in ("FAILED", "SUSPENDED"):
                return {"updated": True, "status": "FAILED", "error": f"Cloud TPU QueuedResource entered state {state}."}
            return {"updated": False, "status": "PROVISIONING", "operation_note": f"Cloud TPU QueuedResource '{name}' state: {state or 'WAITING'}."}
        except Exception as exc:
            return {"updated": False, "status": "PROVISIONING", "operation_note": f"Could not query Cloud TPU API: {exc}"}

    if op_name:
        try:
            op = compute_v1.ZoneOperationsClient().get(project=project_id, zone=zone, operation=op_name)
            op_status = str(getattr(op, "status", "") or "").upper()
            op_err = getattr(op, "error", None)
            errs = getattr(op_err, "errors", None) if op_err else None
            if errs:
                msg = "; ".join(f"{getattr(e, 'code', 'ERROR')}: {getattr(e, 'message', '')}" for e in errs)
                return {"updated": True, "status": "FAILED", "error": msg}
            if op_status == "DONE" or str(op_status).endswith("DONE"):
                return {
                    "updated": True,
                    "status": "PROVISIONED",
                    "operation_note": f"Compute Engine operation '{op_name}' completed.",
                }
            return {
                "updated": False,
                "status": "PROVISIONING",
                "operation_note": f"Operation '{op_name}' is still {op_status or 'RUNNING'} in GCP.",
            }
        except NotFound:
            pass
        except GoogleAPIError as exc:
            return {"updated": False, "status": "PROVISIONING", "operation_note": f"Could not query operation: {exc}"}

    # Fallback: check whether the target resource exists directly in Compute Engine
    if name:
        try:
            if kind == "RESERVATION":
                compute_v1.ReservationsClient().get(project=project_id, zone=zone, reservation=name)
            else:
                compute_v1.InstancesClient().get(project=project_id, zone=zone, instance=name)
            return {"updated": True, "status": "PROVISIONED", "operation_note": f"Verified {kind} '{name}' exists in {zone}."}
        except NotFound:
            return {"updated": False, "status": "PROVISIONING", "operation_note": f"{kind} '{name}' not yet visible in {zone}."}
        except GoogleAPIError as exc:
            return {"updated": False, "status": "PROVISIONING", "operation_note": f"Could not verify resource: {exc}"}

    return {"updated": False, "status": "PROVISIONING", "operation_note": "No operation_name recorded yet."}

