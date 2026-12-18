from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from typing import Any, Optional
from urllib.parse import quote

import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.api_core.exceptions import GoogleAPIError
from google.cloud import compute_v1
from google.cloud import logging as cloud_logging
import httpx

from gpu_hunter_mcp.catalog import (
    GEO_PREFIXES,
    GPU_CATALOG,
    GPUSpec,
    MachineShape,
    resolve_machine_shape,
)
from gpu_hunter_mcp.pricing import estimate_hourly_cost


def _extract_region_from_zone(zone: str) -> str:
    return zone.rsplit("-", 1)[0]


def _matches_geo(region: str, geo_constraint: str) -> bool:
    prefixes = GEO_PREFIXES.get(geo_constraint, GEO_PREFIXES["GLOBAL"])
    return region.startswith(prefixes)


def _fetch_stockouts_by_zone(project_id: str, lookback_hours: int = 48) -> dict[str, int]:
    """Query Cloud Logging for recent ZONE_RESOURCE_POOL_EXHAUSTED events."""
    counts: dict[str, int] = {}
    try:
        client = cloud_logging.Client(project=project_id)
        since = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        filter_str = (
            f'timestamp >= "{since}" AND '
            'protoPayload.status.message:"ZONE_RESOURCE_POOL_EXHAUSTED"'
        )
        for entry in client.list_entries(filter_=filter_str, max_results=50):
            loc = getattr(entry, "resource", None)
            zone = ""
            if loc and getattr(loc, "labels", None):
                zone = loc.labels.get("zone", "")
            if zone:
                counts[zone] = counts.get(zone, 0) + 1
    except Exception:
        # Logging API may have no entries or viewer role omitted; fail open with empty telemetry.
        pass
    return counts


def _fetch_idle_reservations(project_id: str) -> dict[str, int]:
    """Return idle GPU reservation counts keyed by 'zone:gpu_type' (including Shared Reservations)."""
    idle: dict[str, int] = {}
    try:
        res_client = compute_v1.ReservationsClient()
        for scope, scoped in res_client.aggregated_list(project=project_id):
            if not scope.startswith("zones/") or not scoped.reservations:
                continue
            zone = scope.split("/", 1)[1]
            for r in scoped.reservations:
                spec = getattr(r, "specific_reservation", None)
                if not spec:
                    continue
                avail = max(0, int(spec.count) - int(spec.in_use_count))
                if avail <= 0:
                    continue
                share_settings = getattr(r, "share_settings", None)
                share_type = str(getattr(share_settings, "share_type", "") or "").upper()
                is_shared = share_type == "SPECIFIC_PROJECTS"
                props = getattr(spec, "instance_properties", None)
                accels = getattr(props, "guest_accelerators", []) if props else []
                for acc in accels:
                    key = f"{zone}:{acc.accelerator_type}"
                    idle[key] = idle.get(key, 0) + avail * int(acc.accelerator_count)
                    if is_shared:
                        idle[f"shared:{key}"] = idle.get(f"shared:{key}", 0) + avail * int(acc.accelerator_count)
    except Exception:
        pass
    return idle


def _fetch_tpu_live_quotas(project_id: str) -> dict[str, dict[str, float]]:
    """
    Queries GCP Cloud Quotas API (cloudquotas.googleapis.com) for live per-zone Cloud TPU chip
    quota limits (v6e Trillium, v5e, v5p). Returns {zone_or_region: {metric_name: free_limit}}.
    Fails open with {} if cloudquotas.googleapis.com is not enabled yet.
    """
    try:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not creds.valid or not creds.token:
            creds.refresh(GoogleAuthRequest())
        token = str(creds.token) if creds.token else ""
    except Exception:
        return {}
    if not token:
        return {}

    url = f"https://cloudquotas.googleapis.com/v1/projects/{project_id}/locations/global/services/tpu.googleapis.com/quotaInfos"
    quotas: dict[str, dict[str, float]] = {}
    try:
        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params={"pageSize": "200"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return {}
        data = resp.json()
    except Exception:
        return {}

    for info in data.get("quotaInfos") or []:
        qid = str(info.get("quotaId") or "").lower()
        metric = str(info.get("metric") or "").lower()
        joined = f"{qid} {metric}"
        is_spot = "preemptible" in joined or "spot" in joined
        mapped_metric = ""
        if "v6e" in joined:
            mapped_metric = "PREEMPTIBLE_TPU_V6E_CHIPS" if is_spot else "TPU_V6E_CHIPS"
        elif "v5e" in joined or "v5lite" in joined:
            mapped_metric = "PREEMPTIBLE_TPU_V5E_CHIPS" if is_spot else "TPU_V5E_CHIPS"
        elif "v5p" in joined:
            mapped_metric = "PREEMPTIBLE_TPU_V5P_CHIPS" if is_spot else "TPU_V5P_CHIPS"
        if not mapped_metric:
            continue
        for dim_info in info.get("dimensionsInfos") or []:
            dims = dim_info.get("dimensions") or {}
            loc = str(dims.get("zone") or dims.get("region") or "global").strip()
            details = dim_info.get("details") or {}
            val = details.get("value")
            if val is None:
                continue
            try:
                limit_val = float(val)
            except Exception:
                continue
            quotas.setdefault(loc, {})[mapped_metric] = max(quotas.get(loc, {}).get(mapped_metric, 0.0), limit_val)
    return quotas


def _build_quota_uplift_cli(project_id: str, region: str, zone: str, spec: GPUSpec, required_units: int) -> str:
    if spec.resource_category == "TPU":
        service = "tpu.googleapis.com"
        dim_flag = f"--dimensions=zone={zone}"
    else:
        service = "compute.googleapis.com"
        dim_flag = f"--dimensions=region={region}"
    pref_id = f"ch-{spec.slug[:16]}-{region}".replace("_", "-")
    return (
        f"gcloud beta quotas preferences create {pref_id} "
        f"--project={project_id} --service={service} --quota-id={spec.od_quota_metric} "
        f"--preferred-value={required_units} {dim_flag}"
    )


def _get_compute_readonly_token() -> str | None:
    """Fetches an ADC OAuth2 access token for read-only Compute Engine Advice REST calls."""
    try:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/compute.readonly"])
        if not creds.valid or not creds.token:
            creds.refresh(GoogleAuthRequest())
        return str(creds.token) if creds.token else None
    except Exception:
        return None


def _query_spot_advisor_region(
    project_id: str,
    region: str,
    spec: GPUSpec,
    shape: MachineShape,
    zones: list[str],
    access_token: str,
) -> dict[str, dict[str, Any]]:
    """Queries GCP Compute Engine Spot Capacity Advisor (compute/beta advice/capacity) for one region."""
    if not zones or not access_token:
        return {}
    selection: dict[str, Any] = {"machineTypes": [shape.machine_type]}
    if shape.attach_guest_accelerators:
        selection["guestAccelerators"] = [
            {"acceleratorType": spec.slug, "acceleratorCount": shape.gpus_per_vm}
        ]
    body = {
        "distributionPolicy": {
            "targetShape": "ANY_SINGLE_ZONE",
            "zones": [{"zone": f"zones/{z}"} for z in sorted(set(zones))],
        },
        "instanceFlexibilityPolicy": {
            "instanceSelections": {"primary": selection},
        },
        "instanceProperties": {
            "scheduling": {"provisioningModel": "SPOT"},
        },
        "size": max(1, shape.vm_count),
    }
    url = f"https://compute.googleapis.com/compute/beta/projects/{project_id}/regions/{region}/advice/capacity"
    try:
        resp = httpx.post(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=10.0,
        )
        if resp.status_code != 200:
            return {}
        data = resp.json()
    except Exception:
        return {}

    scored: dict[str, dict[str, Any]] = {}
    for rec in data.get("recommendations") or []:
        scores = rec.get("scores") or {}
        obtainability = scores.get("obtainability")
        est_uptime = scores.get("estimatedUptime")
        for shard in rec.get("shards") or []:
            raw_zone = str(shard.get("zone") or "")
            zone_name = raw_zone.rsplit("/", 1)[-1] if raw_zone else ""
            if not zone_name:
                continue
            key = f"{zone_name}:{spec.slug}"
            prev = scored.get(key)
            ob_val = float(obtainability) if obtainability is not None else None
            if prev is None or (ob_val is not None and (prev.get("obtainability") or -1.0) < ob_val):
                scored[key] = {
                    "obtainability": round(ob_val, 3) if ob_val is not None else None,
                    "estimated_uptime": str(est_uptime) if est_uptime else None,
                }
    return scored


def _fetch_spot_capacity_advice(
    project_id: str,
    region_tasks: list[tuple[str, GPUSpec, MachineShape, list[str]]],
    max_regions: int = 6,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Fetches Spot Capacity Advisor scores in parallel for top candidate (region, spec) pairs."""
    if not region_tasks:
        return {}, 0
    access_token = _get_compute_readonly_token()
    if not access_token:
        return {}, 0

    selected = region_tasks[:max_regions]
    combined: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(6, len(selected))) as pool:
        futures = [
            pool.submit(_query_spot_advisor_region, project_id, reg, spec, shape, zones, access_token)
            for reg, spec, shape, zones in selected
        ]
        for fut in futures:
            try:
                combined.update(fut.result())
            except Exception:
                pass
    return combined, len(selected)


def _build_console_links(project_id: str, region: str, zone: str, spec: GPUSpec, shape: MachineShape) -> dict[str, str]:
    quota_url = (
        f"https://console.cloud.google.com/iam-admin/quotas?project={project_id}"
        f"&pageState=(%22allQuotasTable%22:(%22f%22:%22{quote(spec.od_quota_metric)}%22))"
    )
    if spec.resource_category == "TPU":
        vm_url = f"https://console.cloud.google.com/compute/tpus/add?project={project_id}"
    else:
        vm_url = (
            f"https://console.cloud.google.com/compute/instancesAdd?project={project_id}"
            f"&zone={zone}&machineType={shape.machine_type}"
        )
    logs_url = (
        "https://console.cloud.google.com/logs/query;query="
        f"{quote('protoPayload.status.message:\"ZONE_RESOURCE_POOL_EXHAUSTED\"')}?project={project_id}"
    )
    return {
        "quota_request_url": quota_url,
        "create_vm_url": vm_url,
        "stockout_logs_url": logs_url,
    }


def _build_cli_command(project_id: str, zone: str, spec: GPUSpec, shape: MachineShape, model: str) -> str:
    short = spec.slug.replace("nvidia-", "").replace("tesla-", "")
    if spec.resource_category == "TPU":
        qr_name = f"tpu-{short}-{shape.total_gpus}"
        base = (
            f"gcloud compute tpus queued-resources create {qr_name} "
            f"--project={project_id} --zone={zone} "
            f"--node-id={qr_name}-node --accelerator-type={shape.machine_type} "
            f"--runtime-version={spec.tpu_runtime_version}"
        )
        if model == "SPOT":
            return f"{base} --spot"
        if model == "DWS_FLEX_START":
            return f"{base} --provisioning-model=FLEX_START --max-run-duration=7d"
        return base

    if spec.resource_category == "CPU_MEM":
        if model == "RESERVATION":
            return (
                f"gcloud compute reservations create cpu-res-{short} "
                f"--project={project_id} --zone={zone} "
                f"--vm-count={shape.vm_count} --machine-type={shape.machine_type} "
                f"--require-specific-reservation"
            )
        if model == "SPOT":
            return (
                f"gcloud compute instances create cpu-spot-{short} "
                f"--project={project_id} --zone={zone} "
                f"--machine-type={shape.machine_type} "
                f"--provisioning-model=SPOT --instance-termination-action=STOP"
            )
        if model == "DWS_FLEX_START":
            return (
                f"gcloud compute instances create cpu-dws-{short} "
                f"--project={project_id} --zone={zone} "
                f"--machine-type={shape.machine_type} "
                f"--provisioning-model=FLEX_START --max-run-duration=7d"
            )
        return (
            f"gcloud compute instances create cpu-od-{short} "
            f"--project={project_id} --zone={zone} "
            f"--machine-type={shape.machine_type}"
        )

    accel_flag = (
        f" --accelerator=type={spec.slug},count={shape.gpus_per_vm}"
        if shape.attach_guest_accelerators
        else ""
    )
    if model == "RESERVATION":
        return (
            f"gcloud compute reservations create gpu-res-{short} "
            f"--project={project_id} --zone={zone} "
            f"--vm-count={shape.vm_count} --machine-type={shape.machine_type}{accel_flag} "
            f"--require-specific-reservation"
        )
    if model == "SPOT":
        return (
            f"gcloud compute instances create gpu-spot-{short} "
            f"--project={project_id} --zone={zone} "
            f"--machine-type={shape.machine_type}{accel_flag} "
            f"--maintenance-policy=TERMINATE --provisioning-model=SPOT --instance-termination-action=STOP"
        )
    if model == "DWS_FLEX_START":
        return (
            f"gcloud compute instances create gpu-dws-{short} "
            f"--project={project_id} --zone={zone} "
            f"--machine-type={shape.machine_type}{accel_flag} "
            f"--maintenance-policy=TERMINATE --provisioning-model=FLEX_START --max-run-duration=7d"
        )
    return (
        f"gcloud compute instances create gpu-od-{short} "
        f"--project={project_id} --zone={zone} "
        f"--machine-type={shape.machine_type}{accel_flag} "
        f"--maintenance-policy=TERMINATE"
    )


def run_gpu_hunt(
    project_id: str,
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: str = "ANY",
    geo_constraint: str = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
    include_capacity_advice: bool = True,
    include_all_options: bool = False,
) -> dict[str, Any]:
    """Execute live read-only GCP GPU inspection across regions/zones."""
    primary_spec = GPU_CATALOG.get(gpu_type)
    if not primary_spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'. Supported: {', '.join(GPU_CATALOG.keys())}")

    target_specs: list[tuple[GPUSpec, bool]] = [(primary_spec, False)]
    if allow_fallback:
        for fb_slug in primary_spec.fallbacks:
            if fb_slug in GPU_CATALOG:
                target_specs.append((GPU_CATALOG[fb_slug], True))

    shapes_by_slug: dict[str, MachineShape] = {
        spec.slug: resolve_machine_shape(spec, gpu_count)
        for spec, _ in target_specs
    }

    # 1. Fetch all regional quotas in one call
    regions_client = compute_v1.RegionsClient()
    regional_quotas: dict[str, dict[str, tuple[float, float]]] = {}
    for reg in regions_client.list(project=project_id):
        if not _matches_geo(reg.name, geo_constraint):
            continue
        q_map: dict[str, tuple[float, float]] = {}
        for q in reg.quotas:
            q_map[q.metric] = (float(q.limit), float(q.usage))
        regional_quotas[reg.name] = q_map

    # 2. Fetch zone offerings by resource category (GPU / TPU / CPU_MEM)
    zones_by_gpu: dict[str, list[str]] = {spec.slug: [] for spec, _ in target_specs}
    gpu_specs = [spec for spec, _ in target_specs if spec.resource_category == "GPU"]
    tpu_specs = [spec for spec, _ in target_specs if spec.resource_category == "TPU"]
    cpu_specs = [spec for spec, _ in target_specs if spec.resource_category == "CPU_MEM"]

    if gpu_specs:
        accel_client = compute_v1.AcceleratorTypesClient()
        slug_filter = " OR ".join(f'name="{spec.slug}"' for spec in gpu_specs)
        agg_req = compute_v1.AggregatedListAcceleratorTypesRequest(project=project_id, filter=slug_filter)
        for scope, scoped in accel_client.aggregated_list(request=agg_req):
            if not scope.startswith("zones/") or not scoped.accelerator_types:
                continue
            zone = scope.split("/", 1)[1]
            region = _extract_region_from_zone(zone)
            if region not in regional_quotas:
                continue
            for acc in scoped.accelerator_types:
                if acc.name in zones_by_gpu:
                    zones_by_gpu[acc.name].append(zone)

    if tpu_specs:
        for spec in tpu_specs:
            for zone in spec.supported_zones:
                region = _extract_region_from_zone(zone)
                if _matches_geo(region, geo_constraint):
                    zones_by_gpu[spec.slug].append(zone)

    if cpu_specs:
        mt_to_slugs: dict[str, list[str]] = {}
        for spec in cpu_specs:
            mt = shapes_by_slug[spec.slug].machine_type
            mt_to_slugs.setdefault(mt, []).append(spec.slug)
        try:
            mt_client = compute_v1.MachineTypesClient()
            mt_filter = " OR ".join(f'name="{mt}"' for mt in mt_to_slugs)
            mt_req = compute_v1.AggregatedListMachineTypesRequest(project=project_id, filter=mt_filter)
            for scope, scoped in mt_client.aggregated_list(request=mt_req):
                if not scope.startswith("zones/") or not scoped.machine_types:
                    continue
                zone = scope.split("/", 1)[1]
                region = _extract_region_from_zone(zone)
                if region not in regional_quotas:
                    continue
                for mt_obj in scoped.machine_types:
                    for slug in mt_to_slugs.get(mt_obj.name, []):
                        zones_by_gpu[slug].append(zone)
        except Exception:
            # Graceful fallback if MachineTypes API is unavailable or mocked out
            for spec in cpu_specs:
                for reg in regional_quotas:
                    zones_by_gpu[spec.slug].append(f"{reg}-a")

    # 3. Fetch stockout logs, idle/shared reservations, and live TPU Cloud Quotas (when hunting TPUs)
    stockouts = _fetch_stockouts_by_zone(project_id)
    idle_res = _fetch_idle_reservations(project_id)
    tpu_live_quotas = _fetch_tpu_live_quotas(project_id) if tpu_specs else {}

    # 3b. Query GCP Spot Capacity Advisor (compute/beta advice/capacity) on top candidate regions
    spot_advice: dict[str, dict[str, Any]] = {}
    probed_spot_regions = 0
    if include_capacity_advice and consumption_model in ("ANY", "SPOT", "DWS_FLEX_START"):
        preferred_hubs = {
            "us-central1": 0,
            "europe-west1": 1,
            "europe-west4": 2,
            "us-east4": 3,
            "us-west1": 4,
            "us-east1": 5,
            "asia-southeast1": 6,
            "asia-northeast1": 7,
        }
        prioritized_tasks: list[tuple[int, int, str, GPUSpec, MachineShape, list[str]]] = []
        for spec, is_fallback in target_specs:
            if spec.resource_category == "TPU":
                continue  # Compute Engine advice/capacity is for GCE VMs (GPU & CPU_MEM), not Cloud TPU API
            shape = shapes_by_slug[spec.slug]
            reg_to_zones: dict[str, list[str]] = {}
            for z in sorted(set(zones_by_gpu.get(spec.slug, []))):
                reg_to_zones.setdefault(_extract_region_from_zone(z), []).append(z)
            for reg, reg_zones in reg_to_zones.items():
                q_map = regional_quotas.get(reg, {})
                sp_lim, sp_use = q_map.get(spec.spot_quota_metric, (0.0, 0.0))
                sp_free = max(0.0, sp_lim - sp_use)
                req_units = (shape.vcpus_per_vm * shape.vm_count) if spec.resource_category == "CPU_MEM" else shape.total_gpus
                priority = (0 if not is_fallback else 10) + (0 if sp_free >= req_units else 5)
                hub_rank = preferred_hubs.get(reg, 50)
                prioritized_tasks.append((priority, hub_rank, reg, spec, shape, reg_zones))
        prioritized_tasks.sort(key=lambda item: (item[0], item[1], item[2]))
        spot_advice, probed_spot_regions = _fetch_spot_capacity_advice(
            project_id,
            [(reg, spec, shape, zs) for _, _, reg, spec, shape, zs in prioritized_tasks],
        )

    # 4. Score and rank candidate options with live Cloud Billing SKU pricing (Accelerator + vCPU + RAM)
    options: list[dict[str, Any]] = []
    for spec, is_fallback in target_specs:
        shape = shapes_by_slug[spec.slug]
        required_units = (
            shape.vcpus_per_vm * shape.vm_count
            if spec.resource_category == "CPU_MEM"
            else shape.total_gpus
        )
        for zone in sorted(set(zones_by_gpu.get(spec.slug, []))):
            region = _extract_region_from_zone(zone)
            q_map = regional_quotas.get(region, {})

            if spec.resource_category == "CPU_MEM":
                # Check family CPU quota first, falling back to generic regional CPUS quota
                od_lim, od_use = q_map.get(spec.od_quota_metric, q_map.get("CPUS", (0.0, 0.0)))
                sp_lim, sp_use = q_map.get(spec.spot_quota_metric, q_map.get("PREEMPTIBLE_CPUS", (0.0, 0.0)))
            else:
                od_lim, od_use = q_map.get(spec.od_quota_metric, (0.0, 0.0))
                sp_lim, sp_use = q_map.get(spec.spot_quota_metric, (0.0, 0.0))

            od_free = max(0.0, od_lim - od_use)
            sp_free = max(0.0, sp_lim - sp_use)
            zone_stockouts = stockouts.get(zone, 0)
            res_free = idle_res.get(f"{zone}:{spec.slug}", 0)
            is_shared_res = idle_res.get(f"shared:{zone}:{spec.slug}", 0) >= required_units
            advice_entry = spot_advice.get(f"{zone}:{spec.slug}")
            spot_obtainability = advice_entry.get("obtainability") if advice_entry else None
            spot_est_uptime = advice_entry.get("estimated_uptime") if advice_entry else None

            # Merge live Cloud Quotas API readings for TPUs if available
            tpu_quota_checked = False
            if spec.resource_category == "TPU" and tpu_live_quotas:
                tq_zone = tpu_live_quotas.get(zone) or tpu_live_quotas.get(region) or tpu_live_quotas.get("global") or {}
                if spec.od_quota_metric in tq_zone or spec.spot_quota_metric in tq_zone:
                    tpu_quota_checked = True
                    od_free = float(tq_zone.get(spec.od_quota_metric, 0.0))
                    sp_free = float(tq_zone.get(spec.spot_quota_metric, 0.0))

            # Determine best consumption path
            if spec.resource_category == "TPU":
                if tpu_quota_checked and od_free < required_units and sp_free < required_units:
                    path = "QUOTA_INCREASE_NEEDED"
                    approval_type = "Google Approval Required (TPU Quota)"
                    score = 35
                elif consumption_model == "SPOT" and (not tpu_quota_checked or sp_free >= required_units):
                    path = "SPOT"
                    approval_type = "Self-Service (Cloud TPU Queued Resource)"
                    score = 80
                elif consumption_model == "ON_DEMAND" and (not tpu_quota_checked or od_free >= required_units):
                    path = "ON_DEMAND"
                    approval_type = "Self-Service (Cloud TPU Queued Resource)"
                    score = 88 if tpu_quota_checked else 84
                elif tpu_quota_checked and od_free >= required_units:
                    path = "ON_DEMAND"
                    approval_type = "Self-Service (Cloud TPU Quota Ready)"
                    score = 90
                else:
                    path = "DWS_FLEX_START" if spec.supports_calendar_mode else "SPOT"
                    approval_type = "Self-Service (Cloud TPU Queued Resource)"
                    score = 82
            elif res_free >= required_units:
                path = "RESERVATION"
                approval_type = "Self-Service (Shared Reservation)" if is_shared_res else "Self-Service (Idle Reservation)"
                score = 98
            elif consumption_model in ("ANY", "ON_DEMAND") and od_free >= required_units:
                path = "ON_DEMAND"
                approval_type = "Self-Service (Quota Ready)"
                score = 92
            elif consumption_model in ("ANY", "SPOT", "DWS_FLEX_START") and sp_free >= required_units:
                path = "DWS_FLEX_START" if consumption_model == "DWS_FLEX_START" else "SPOT"
                approval_type = "Self-Service (Spot / DWS Quota)"
                score = 78
            else:
                path = "QUOTA_INCREASE_NEEDED"
                approval_type = "Google Approval Required"
                score = 35

            pricing_model = "ON_DEMAND" if path in ("RESERVATION", "QUOTA_INCREASE_NEEDED") else path
            cost_breakdown = estimate_hourly_cost(spec, shape, region=region, consumption_model=pricing_model)
            est_hr = cost_breakdown["total_hourly_usd"]

            if is_fallback:
                score -= 18
            if zone_stockouts > 0:
                score -= min(25, zone_stockouts * 10)
            if spot_obtainability is not None and path in ("SPOT", "DWS_FLEX_START", "QUOTA_INCREASE_NEEDED"):
                if spot_obtainability >= 0.8:
                    score += 6
                elif spot_obtainability <= 0.2:
                    score -= 8
            if gcs_bucket_region and gcs_bucket_region != region:
                egress_warning = f"GCS bucket in {gcs_bucket_region} -> cross-region egress to {region}"
                score -= 5
            else:
                egress_warning = None

            options.append({
                "project_id": project_id,
                "score": max(0, min(100, score)),
                "region": region,
                "zone": zone,
                "gpu_type": spec.slug,
                "gpu_display": spec.display_name,
                "resource_category": spec.resource_category,
                "is_fallback": is_fallback,
                "is_shared_reservation": is_shared_res,
                "machine_type": shape.machine_type,
                "tpu_topology": shape.tpu_topology,
                "gpus_per_vm": shape.gpus_per_vm,
                "vm_count": shape.vm_count,
                "total_gpus": shape.total_gpus,
                "vcpus_total": cost_breakdown["vcpus_total"],
                "ram_gb_total": cost_breakdown["ram_gb_total"],
                "sizing_note": shape.sizing_note,
                "consumption_path": path,
                "approval_type": approval_type,
                "quota_od_free": od_free,
                "quota_spot_free": sp_free,
                "tpu_quota_live_checked": tpu_quota_checked,
                "recent_stockouts_48h": zone_stockouts,
                "spot_obtainability": spot_obtainability,
                "spot_estimated_uptime": spot_est_uptime,
                "supports_calendar_mode": spec.supports_calendar_mode,
                "est_hourly_usd": est_hr,
                "cost_breakdown": cost_breakdown,
                "egress_warning": egress_warning,
                "cli_command": _build_cli_command(project_id, zone, spec, shape, path),
                "quota_uplift_cli": _build_quota_uplift_cli(project_id, region, zone, spec, required_units),
                "console_links": _build_console_links(project_id, region, zone, spec, shape),
            })

    options.sort(key=lambda x: (-x["score"], x["est_hourly_usd"]))
    top_options = options[:12]

    ready_self_serve = [o for o in top_options if o["approval_type"].startswith("Self-Service")]
    if ready_self_serve:
        best = ready_self_serve[0]
        spot_note = ""
        if best.get("spot_obtainability") is not None:
            spot_note = f", Spot obtainability: {int(best['spot_obtainability'] * 100)}%"
        diagnosis = (
            f"Self-service launch available: {best['total_gpus']}x {best['gpu_display']} ({best['vm_count']}x {best['machine_type']}) "
            f"in {best['zone']} via {best['consumption_path']} "
            f"(On-Demand free: {best['quota_od_free']:g}, Spot free: {best['quota_spot_free']:g}{spot_note})."
        )
    elif top_options:
        primary_shape = shapes_by_slug[primary_spec.slug]
        cal_hint = (
            " You can also call check_future_capacity to inspect GCP Calendar Mode future reservation windows."
            if primary_spec.supports_calendar_mode
            else ""
        )
        diagnosis = (
            f"No immediate self-service quota found for {primary_shape.total_gpus}x {primary_spec.display_name} "
            f"({primary_shape.vm_count}x {primary_shape.machine_type}) under geo={geo_constraint}. "
            f"Google approval (Quota Uplift / Future Reservation) required—use the GTM Escalation JSON below.{cal_hint}"
        )
    else:
        diagnosis = f"No zones found offering {primary_spec.display_name} under geo={geo_constraint}."

    escalation_bundle = {
        "project_id": project_id,
        "requested_gpu": gpu_type,
        "gpu_count": gpu_count,
        "resolved_shape": {
            "machine_type": shapes_by_slug[primary_spec.slug].machine_type,
            "vm_count": shapes_by_slug[primary_spec.slug].vm_count,
            "total_gpus": shapes_by_slug[primary_spec.slug].total_gpus,
        },
        "geo_constraint": geo_constraint,
        "gcs_bucket_region": gcs_bucket_region,
        "stockout_zones_48h": stockouts,
        "candidate_regions": sorted({o["region"] for o in top_options[:5]}),
        "notes": "Auto-generated by Capacity Hunter MCP for Google Cloud Account Team capacity intake.",
    }

    payload: dict[str, Any] = {
        "project_id": project_id,
        "requested": {
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "consumption_model": consumption_model,
            "geo_constraint": geo_constraint,
            "allow_fallback": allow_fallback,
            "gcs_bucket_region": gcs_bucket_region,
            "include_capacity_advice": include_capacity_advice,
        },
        "diagnosis": diagnosis,
        "total_candidates_evaluated": len(options),
        "spot_advisor_summary": {
            "regions_probed": probed_spot_regions,
            "zones_scored": len(spot_advice),
        },
        "top_options": top_options,
        "gtm_escalation_json": escalation_bundle,
    }
    if include_all_options:
        payload["all_options"] = options
    return payload


def _query_calendar_mode_region(
    project_id: str,
    region: str,
    spec: GPUSpec,
    shape: MachineShape,
    min_duration_days: int,
    max_duration_days: int,
    start_earliest: str,
    start_latest: str,
) -> dict[str, Any]:
    """Queries Compute Engine v1 AdviceClient.calendar_mode for one region."""
    advice_cli = (
        f"gcloud compute advice calendar-mode --project={project_id} --region={region} "
        f"--machine-type={shape.machine_type} --vm-count={shape.vm_count} "
        f"--duration-range=min={min_duration_days}d,max={max_duration_days}d"
    )
    try:
        client = compute_v1.AdviceClient()
        spec_req = compute_v1.FutureResourcesSpec(
            deployment_type="DENSE",
            target_resources=compute_v1.FutureResourcesSpecTargetResources(
                specific_sku_resources=compute_v1.FutureResourcesSpecSpecificSKUResources(
                    machine_type=shape.machine_type,
                    instance_count=shape.vm_count,
                ),
            ),
            time_range_spec=compute_v1.FlexibleTimeRange(
                min_duration=f"{min_duration_days * 86400}s",
                max_duration=f"{max_duration_days * 86400}s",
                start_time_not_earlier_than=start_earliest,
                start_time_not_later_than=start_latest,
            ),
        )
        rpc_req = compute_v1.CalendarModeAdviceRpcRequest(
            project=project_id,
            region=region,
            calendar_mode_advice_request_resource=compute_v1.CalendarModeAdviceRequest(
                future_resources_specs={"spec": spec_req},
            ),
        )
        resp = client.calendar_mode(request=rpc_req)
    except GoogleAPIError as exc:
        msg = str(exc)
        status = "permission_required" if ("403" in msg or "calendarMode" in msg or "Permission" in msg) else "unavailable"
        hint = (
            "Grant compute.advice.calendarMode (included in roles/compute.futureReservationUser or Enable Live Provisioning) "
            "or run the gcloud command below directly under your own GCP user."
            if status == "permission_required"
            else "Calendar Mode future availability may require an enterprise billing/allowlisted project or a different region."
        )
        return {
            "region": region,
            "status": status,
            "windows": [],
            "reason": msg,
            "hint": hint,
            "advice_cli": advice_cli,
        }
    except Exception as exc:
        return {
            "region": region,
            "status": "error",
            "windows": [],
            "reason": str(exc),
            "advice_cli": advice_cli,
        }

    windows: list[dict[str, Any]] = []
    for rec in getattr(resp, "recommendations", []) or []:
        per_spec = getattr(rec, "recommendations_per_spec", {}) or {}
        for _, item in per_spec.items():
            raw_loc = str(getattr(item, "location", "") or "")
            zone = raw_loc.rsplit("/", 1)[-1] if raw_loc else ""
            start_t = str(getattr(item, "start_time", "") or "")
            end_t = str(getattr(item, "end_time", "") or "")
            rec_type = str(getattr(item, "recommendation_type", "") or "")
            other_locs = {}
            for loc_k, loc_v in (getattr(item, "other_locations", {}) or {}).items():
                other_locs[str(loc_k)] = {
                    "status": str(getattr(loc_v, "status", "") or ""),
                    "details": str(getattr(loc_v, "details", "") or ""),
                }
            fr_cli = (
                f"gcloud compute future-reservations create fr-{spec.slug.replace('nvidia-', '')} "
                f"--project={project_id} --zone={zone or region + '-a'} "
                f"--planning-status=SUBMIT --name-prefix=res-{spec.slug.replace('nvidia-', '')} "
                f"--total-count={shape.vm_count} --machine-type={shape.machine_type} "
                f"--start-time={start_t} --end-time={end_t}"
                if start_t and end_t
                else None
            )
            windows.append({
                "zone": zone,
                "start_time": start_t,
                "end_time": end_t,
                "recommendation_type": rec_type,
                "other_locations": other_locs,
                "future_reservation_cli": fr_cli,
            })

    return {
        "region": region,
        "status": "available" if windows else "no_windows_found",
        "windows": windows,
        "advice_cli": advice_cli,
    }


def run_calendar_mode_check(
    project_id: str,
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    region: Optional[str] = None,
    geo_constraint: str = "GLOBAL",
    min_duration_days: int = 1,
    max_duration_days: int = 7,
    start_window_days: int = 30,
) -> dict[str, Any]:
    """Probes GCP Compute Engine Calendar Mode (advice.calendarMode) for future GPU reservation windows."""
    spec = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unsupported gpu_type '{gpu_type}'. Supported: {', '.join(GPU_CATALOG.keys())}")
    if not spec.supports_calendar_mode:
        supported_cal = [k for k, v in GPU_CATALOG.items() if v.supports_calendar_mode]
        raise ValueError(
            f"GCP Calendar Mode is only supported on high-demand GPU machine types ({', '.join(supported_cal)}), "
            f"not '{gpu_type}'."
        )
    if min_duration_days < 1 or max_duration_days < min_duration_days or max_duration_days > 90:
        raise ValueError("Duration must satisfy 1 <= min_duration_days <= max_duration_days <= 90.")

    shape = resolve_machine_shape(spec, gpu_count)

    target_regions: list[str] = []
    if region and region.strip():
        target_regions = [region.strip()]
    else:
        accel_client = compute_v1.AcceleratorTypesClient()
        agg_req = compute_v1.AggregatedListAcceleratorTypesRequest(
            project=project_id,
            filter=f'name="{spec.slug}"',
        )
        found_regions: set[str] = set()
        for scope, scoped in accel_client.aggregated_list(request=agg_req):
            if not scope.startswith("zones/") or not scoped.accelerator_types:
                continue
            reg_name = _extract_region_from_zone(scope.split("/", 1)[1])
            if _matches_geo(reg_name, geo_constraint):
                found_regions.add(reg_name)
        target_regions = sorted(found_regions)[:5]

    now = datetime.now(timezone.utc)
    # GCP Calendar Mode requires >= 87h lead time for GPU VMs; use 88h for clock-skew safety.
    start_earliest_dt = now + timedelta(hours=88)
    start_latest_dt = start_earliest_dt + timedelta(days=max(1, min(start_window_days, 90)))
    start_earliest = start_earliest_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    start_latest = start_latest_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    results: list[dict[str, Any]] = []
    if target_regions:
        with ThreadPoolExecutor(max_workers=min(5, len(target_regions))) as pool:
            futs = [
                pool.submit(
                    _query_calendar_mode_region,
                    project_id,
                    reg,
                    spec,
                    shape,
                    min_duration_days,
                    max_duration_days,
                    start_earliest,
                    start_latest,
                )
                for reg in target_regions
            ]
            for fut in futs:
                results.append(fut.result())

    available_count = sum(len(r.get("windows") or []) for r in results)
    if available_count > 0:
        summary = (
            f"Found {available_count} Calendar Mode future availability window(s) for "
            f"{shape.vm_count}x {shape.machine_type} ({shape.total_gpus}x {spec.display_name})."
        )
    elif not target_regions:
        summary = f"No regions found hosting {spec.display_name} under geo={geo_constraint}."
    else:
        statuses = sorted({r.get("status", "unknown") for r in results})
        summary = (
            f"No immediate Calendar Mode windows returned across {', '.join(target_regions)} "
            f"(statuses: {', '.join(statuses)}). See per-region details and ready-to-run gcloud commands."
        )

    return {
        "project_id": project_id,
        "gpu_type": spec.slug,
        "gpu_display": spec.display_name,
        "machine_type": shape.machine_type,
        "vm_count": shape.vm_count,
        "total_gpus": shape.total_gpus,
        "sizing_note": shape.sizing_note,
        "search_window": {
            "start_time_not_earlier_than": start_earliest,
            "start_time_not_later_than": start_latest,
            "min_duration_days": min_duration_days,
            "max_duration_days": max_duration_days,
        },
        "summary": summary,
        "regions_checked": target_regions,
        "results": results,
    }


def get_configured_target_projects(primary_project: str = "") -> list[str]:
    """Returns deduplicated target GCP projects from ALLOWED_TARGET_PROJECTS + primary_project."""
    raw = os.getenv("ALLOWED_TARGET_PROJECTS", "").strip()
    projects: list[str] = []
    if primary_project.strip():
        projects.append(primary_project.strip())
    for item in raw.split(","):
        p = item.strip()
        if p and p not in projects:
            projects.append(p)
    default_p = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    if default_p and default_p not in projects:
        projects.append(default_p)
    return projects


def run_multi_project_hunt(
    project_ids: list[str],
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: str = "ANY",
    geo_constraint: str = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
    include_capacity_advice: bool = True,
    include_all_options: bool = False,
) -> dict[str, Any]:
    """
    Probes multiple GCP projects in parallel (up to 10 concurrently), merges and ranks all
    zones/quotas/shared reservations across projects, and identifies the strongest project+zone.
    """
    clean_projects = []
    for p in project_ids:
        pid = str(p or "").strip()
        if pid and pid not in clean_projects:
            clean_projects.append(pid)
    if not clean_projects:
        raise ValueError("At least one GCP project_id is required for multi-project hunting.")
    if len(clean_projects) == 1:
        res = run_gpu_hunt(
            project_id=clean_projects[0],
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            consumption_model=consumption_model,
            geo_constraint=geo_constraint,
            allow_fallback=allow_fallback,
            gcs_bucket_region=gcs_bucket_region,
            include_capacity_advice=include_capacity_advice,
            include_all_options=include_all_options,
        )
        res["projects_probed"] = clean_projects
        return res

    combined_options: list[dict[str, Any]] = []
    project_errors: dict[str, str] = {}
    probed_spot_regions = 0
    zones_scored = 0

    def _probe_one(pid: str) -> tuple[str, dict[str, Any] | None, str | None]:
        try:
            r = run_gpu_hunt(
                project_id=pid,
                gpu_type=gpu_type,
                gpu_count=gpu_count,
                consumption_model=consumption_model,
                geo_constraint=geo_constraint,
                allow_fallback=allow_fallback,
                gcs_bucket_region=gcs_bucket_region,
                include_capacity_advice=include_capacity_advice,
                include_all_options=True,
            )
            return pid, r, None
        except Exception as exc:
            return pid, None, str(exc)

    with ThreadPoolExecutor(max_workers=min(10, len(clean_projects))) as pool:
        for pid, res, err in pool.map(_probe_one, clean_projects):
            if err or not res:
                project_errors[pid] = err or "Unknown error"
                continue
            opts = res.get("all_options") or res.get("top_options") or []
            for o in opts:
                o.setdefault("project_id", pid)
                combined_options.append(o)
            sa = res.get("spot_advisor_summary") or {}
            probed_spot_regions += int(sa.get("regions_probed") or 0)
            zones_scored += int(sa.get("zones_scored") or 0)

    combined_options.sort(key=lambda x: (-x["score"], x["est_hourly_usd"]))
    top_options = combined_options[:15]
    ready_self_serve = [o for o in top_options if str(o.get("approval_type") or "").startswith("Self-Service")]

    if ready_self_serve:
        best = ready_self_serve[0]
        diagnosis = (
            f"Multi-project hunt across {len(clean_projects)} projects: best self-service launch available in "
            f"project '{best['project_id']}' — {best['total_gpus']}x {best['gpu_display']} ({best['vm_count']}x {best['machine_type']}) "
            f"in {best['zone']} via {best['consumption_path']} (${float(best['est_hourly_usd']):.2f}/hr, score {best['score']})."
        )
    elif top_options:
        diagnosis = (
            f"Multi-project hunt across {len(clean_projects)} projects ({', '.join(clean_projects)}) found no immediate "
            f"self-service quota for {gpu_count}x {gpu_type} under geo={geo_constraint}. Quota uplift or Calendar Mode required."
        )
    else:
        diagnosis = f"No candidate zones found across {len(clean_projects)} projects for {gpu_type} ({geo_constraint})."

    out: dict[str, Any] = {
        "project_id": clean_projects[0],
        "projects_probed": clean_projects,
        "project_errors": project_errors,
        "requested": {
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "consumption_model": consumption_model,
            "geo_constraint": geo_constraint,
            "allow_fallback": allow_fallback,
            "gcs_bucket_region": gcs_bucket_region,
            "include_capacity_advice": include_capacity_advice,
        },
        "diagnosis": diagnosis,
        "total_candidates_evaluated": len(combined_options),
        "spot_advisor_summary": {
            "regions_probed": probed_spot_regions,
            "zones_scored": zones_scored,
        },
        "top_options": top_options,
    }
    if include_all_options:
        out["all_options"] = combined_options
    return out
