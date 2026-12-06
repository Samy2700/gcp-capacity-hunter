from typing import Any, Literal, Optional
import uuid

from google.api_core.exceptions import GoogleAPIError, NotFound
from google.cloud import compute_v1

from gpu_hunter_mcp.catalog import GPU_CATALOG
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
    """Builds a Compute Engine Instance spec for ON_DEMAND, SPOT, or DWS_FLEX_START."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")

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
        "machine_type": f"zones/{zone}/machineTypes/{spec.default_machine_type}",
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
        "labels": {"managed-by": "gpu-hunter-mcp", "provisioning-model": provisioning_model.lower()},
    }

    if spec.machine_series == "n1-standard":
        payload["guest_accelerators"] = [
            {
                "accelerator_type": f"zones/{zone}/acceleratorTypes/{gpu_type}",
                "accelerator_count": gpu_count,
            }
        ]

    return payload


def build_reservation_payload(
    zone: str,
    gpu_type: str,
    gpu_count: int,
    reservation_name: Optional[str] = None,
) -> dict[str, Any]:
    """Builds a Compute Engine On-Demand Reservation spec."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")

    short_gpu = gpu_type.replace("nvidia-", "").replace("tesla-", "")[:10]
    name = reservation_name or f"gpu-res-{short_gpu}-{uuid.uuid4().hex[:6]}"

    instance_props: dict[str, Any] = {
        "machine_type": spec.default_machine_type,
    }
    if spec.machine_series == "n1-standard":
        instance_props["guest_accelerators"] = [
            {
                "accelerator_type": gpu_type,
                "accelerator_count": gpu_count,
            }
        ]

    return {
        "name": name,
        "zone": zone,
        "specific_reservation_required": True,
        "specific_reservation": {
            "count": 1,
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
    Enforces GCP's rule that Spot and DWS Flex-Start must be VM_INSTANCE (not RESERVATION).
    """
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'.")

    # Enforce GCP rule: Reservations only support ON_DEMAND
    effective_kind: Literal["VM_INSTANCE", "RESERVATION"] = resource_kind
    if effective_kind == "RESERVATION" and provisioning_model != "ON_DEMAND":
        effective_kind = "VM_INSTANCE"

    region = zone.rsplit("-", 1)[0]
    if effective_kind == "RESERVATION":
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
        * gpu_count,
        2,
    )

    # Read-only quota & zone check before saving proposal
    hunt = run_gpu_hunt(
        project_id=project_id,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        consumption_model=provisioning_model,
        geo_constraint="GLOBAL",
        allow_fallback=False,
    )
    matching = [o for o in hunt.get("top_options", []) if o["zone"] == zone]
    zone_check = matching[0] if matching else None

    return {
        "owner_email": owner_email.strip().lower(),
        "status": "AWAITING_APPROVAL",
        "project_id": project_id,
        "region": region,
        "zone": zone,
        "gpu_type": gpu_type,
        "gpu_count": gpu_count,
        "machine_type": spec.default_machine_type,
        "provisioning_model": provisioning_model,
        "resource_kind": effective_kind,
        "gcp_resource_name": gcp_payload["name"],
        "est_hourly_usd": est_hourly,
        "zone_check": zone_check,
        "gcp_payload": gcp_payload,
    }


def execute_gcp_provisioning(doc: dict[str, Any]) -> dict[str, Any]:
    """Executes the immutable gcp_payload locked inside an approved Firestore request."""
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
        return {
            "ok": True,
            "operation_name": op.name,
            "gcp_resource_name": payload["name"],
            "resource_kind": kind,
        }
    except GoogleAPIError as exc:
        return {
            "ok": False,
            "error": str(exc),
        }


def delete_gcp_resource(doc: dict[str, Any]) -> dict[str, Any]:
    """Deletes a live provisioned GCP VM or Reservation before removing the Firestore record."""
    if doc.get("status") != "PROVISIONED":
        return {"gcp_deleted": False, "reason": f"No live GCP resource to tear down (status={doc.get('status')})."}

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
        return {"gcp_deleted": True, "operation_name": op.name, "gcp_resource_name": name, "resource_kind": kind}
    except NotFound:
        return {"gcp_deleted": True, "reason": f"{kind} '{name}' was already deleted in GCP."}
    except GoogleAPIError as exc:
        raise RuntimeError(f"Failed to delete GCP {kind} '{name}' in {zone}: {exc}") from exc
