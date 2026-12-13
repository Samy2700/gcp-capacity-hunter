from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any, Literal, Optional
import uuid

from google.api_core.exceptions import GoogleAPIError, NotFound
from google.cloud import compute_v1

from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape
from gpu_hunter_mcp.gcp_collector import run_gpu_hunt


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

    scheduling: dict[str, Any] = {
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

    payload: dict[str, Any] = {
        "name": name,
        "machine_type": f"zones/{zone}/machineTypes/{shape.machine_type}",
        "disks": [
            {
                "boot": True,
                "auto_delete": True,
                "initialize_params": {
                    "source_image": "projects/debian-cloud/global/images/family/debian-12",
                    "disk_size_gb": 100,
                },
            }
        ],
        "network_interfaces": [network_interface or {"network": "global/networks/default"}],
        "scheduling": scheduling,
        "shielded_instance_config": {
            "enable_secure_boot": True,
            "enable_vtpm": True,
            "enable_integrity_monitoring": True,
        },
        "labels": {"managed-by": "capacity-hunter-mcp", "provisioning-model": provisioning_model.lower()},
    }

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


def build_provisioning_proposal(
    project_id: str,
    zone: str,
    gpu_type: str,
    gpu_count: int,
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"],
    resource_kind: Literal["VM_INSTANCE", "RESERVATION"],
    owner_email: str,
) -> dict[str, Any]:
    """
    Validates quota & zone support and constructs an immutable AWAITING_APPROVAL proposal.
    Enforces GCP's rule that Reservations only support ON_DEMAND (rejecting invalid combinations explicitly).
    """
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")

    if resource_kind == "RESERVATION" and provisioning_model != "ON_DEMAND":
        raise ValueError(
            "Compute Engine Reservations only support provisioning_model='ON_DEMAND'. "
            "Use resource_kind='VM_INSTANCE' for SPOT or DWS_FLEX_START."
        )

    shape = resolve_machine_shape(spec, gpu_count)
    region = zone.rsplit("-", 1)[0]
    if resource_kind == "RESERVATION":
        gcp_payload = build_reservation_payload(zone=zone, gpu_type=gpu_type, gpu_count=gpu_count)
    else:
        net_iface = resolve_network_interface(project_id=project_id, region=region)
        gcp_payload = build_instance_payload(
            project_id=project_id,
            zone=zone,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            provisioning_model=provisioning_model,
            network_interface=net_iface,
        )

    est_hourly = round(
        (spec.hourly_spot_usd if provisioning_model in ("SPOT", "DWS_FLEX_START") else spec.hourly_ondemand_usd)
        * shape.total_gpus,
        2,
    )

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
        "gpu_count": shape.total_gpus,
        "requested_gpu_count": gpu_count,
        "gpus_per_vm": shape.gpus_per_vm,
        "vm_count": shape.vm_count,
        "machine_type": shape.machine_type,
        "sizing_note": shape.sizing_note,
        "provisioning_model": provisioning_model,
        "resource_kind": resource_kind,
        "gcp_resource_name": gcp_payload["name"],
        "est_hourly_usd": est_hourly,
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

