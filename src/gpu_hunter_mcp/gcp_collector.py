from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

from google.cloud import compute_v1
from google.cloud import logging as cloud_logging

from gpu_hunter_mcp.catalog import GEO_PREFIXES, GPU_CATALOG, GPUSpec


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
    """Return idle GPU reservation counts keyed by 'zone:gpu_type'."""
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
                props = getattr(spec, "instance_properties", None)
                accels = getattr(props, "guest_accelerators", []) if props else []
                for acc in accels:
                    key = f"{zone}:{acc.accelerator_type}"
                    idle[key] = idle.get(key, 0) + avail * int(acc.accelerator_count)
    except Exception:
        pass
    return idle


def _build_console_links(project_id: str, region: str, zone: str, spec: GPUSpec) -> dict[str, str]:
    quota_url = (
        f"https://console.cloud.google.com/iam-admin/quotas?project={project_id}"
        f"&pageState=(%22allQuotasTable%22:(%22f%22:%22{quote(spec.od_quota_metric)}%22))"
    )
    vm_url = (
        f"https://console.cloud.google.com/compute/instancesAdd?project={project_id}"
        f"&zone={zone}&machineType={spec.default_machine_type}"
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


def _build_cli_command(project_id: str, zone: str, spec: GPUSpec, gpu_count: int, model: str) -> str:
    if model == "SPOT":
        return (
            f"gcloud compute instances create gpu-train-{spec.slug.split('-')[1]} "
            f"--project={project_id} --zone={zone} "
            f"--machine-type={spec.default_machine_type} "
            f"--provisioning-model=SPOT --instance-termination-action=STOP"
        )
    if model == "DWS_FLEX_START":
        return (
            f"gcloud compute instances create gpu-dws-{spec.slug.split('-')[1]} "
            f"--project={project_id} --zone={zone} "
            f"--machine-type={spec.default_machine_type} "
            f"--provisioning-model=FLEX_START --max-run-duration=7d"
        )
    return (
        f"gcloud compute instances create gpu-train-{spec.slug.split('-')[1]} "
        f"--project={project_id} --zone={zone} "
        f"--machine-type={spec.default_machine_type}"
    )


def run_gpu_hunt(
    project_id: str,
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: str = "ANY",
    geo_constraint: str = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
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

    # 2. Fetch zone accelerator offerings for primary + fallback GPUs
    accel_client = compute_v1.AcceleratorTypesClient()
    zones_by_gpu: dict[str, list[str]] = {spec.slug: [] for spec, _ in target_specs}
    slug_filter = " OR ".join(f'name="{spec.slug}"' for spec, _ in target_specs)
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

    # 3. Fetch stockout logs & idle reservations
    stockouts = _fetch_stockouts_by_zone(project_id)
    idle_res = _fetch_idle_reservations(project_id)

    # 4. Score and rank candidate options
    options: list[dict[str, Any]] = []
    for spec, is_fallback in target_specs:
        for zone in sorted(zones_by_gpu.get(spec.slug, [])):
            region = _extract_region_from_zone(zone)
            q_map = regional_quotas.get(region, {})
            od_lim, od_use = q_map.get(spec.od_quota_metric, (0.0, 0.0))
            sp_lim, sp_use = q_map.get(spec.spot_quota_metric, (0.0, 0.0))
            od_free = max(0.0, od_lim - od_use)
            sp_free = max(0.0, sp_lim - sp_use)
            zone_stockouts = stockouts.get(zone, 0)
            res_free = idle_res.get(f"{zone}:{spec.slug}", 0)

            # Determine best consumption path
            if res_free >= gpu_count:
                path = "RESERVATION"
                approval_type = "Self-Service (Idle Reservation)"
                est_hr = round(spec.hourly_ondemand_usd * gpu_count, 2)
                score = 98
            elif consumption_model in ("ANY", "ON_DEMAND") and od_free >= gpu_count:
                path = "ON_DEMAND"
                approval_type = "Self-Service (Quota Ready)"
                est_hr = round(spec.hourly_ondemand_usd * gpu_count, 2)
                score = 92
            elif consumption_model in ("ANY", "SPOT", "DWS_FLEX_START") and sp_free >= gpu_count:
                path = "DWS_FLEX_START" if consumption_model == "DWS_FLEX_START" else "SPOT"
                approval_type = "Self-Service (Spot / DWS Quota)"
                est_hr = round(spec.hourly_spot_usd * gpu_count, 2)
                score = 78
            else:
                path = "QUOTA_INCREASE_NEEDED"
                approval_type = "Google Approval Required"
                est_hr = round(spec.hourly_ondemand_usd * gpu_count, 2)
                score = 35

            if is_fallback:
                score -= 18
            if zone_stockouts > 0:
                score -= min(25, zone_stockouts * 10)
            if gcs_bucket_region and gcs_bucket_region != region:
                egress_warning = f"GCS bucket in {gcs_bucket_region} -> cross-region egress to {region}"
                score -= 5
            else:
                egress_warning = None

            options.append({
                "score": max(0, score),
                "region": region,
                "zone": zone,
                "gpu_type": spec.slug,
                "gpu_display": spec.display_name,
                "is_fallback": is_fallback,
                "machine_type": spec.default_machine_type,
                "consumption_path": path,
                "approval_type": approval_type,
                "quota_od_free": od_free,
                "quota_spot_free": sp_free,
                "recent_stockouts_48h": zone_stockouts,
                "est_hourly_usd": est_hr,
                "egress_warning": egress_warning,
                "cli_command": _build_cli_command(project_id, zone, spec, gpu_count, path),
                "console_links": _build_console_links(project_id, region, zone, spec),
            })

    options.sort(key=lambda x: (-x["score"], x["est_hourly_usd"]))
    top_options = options[:12]

    ready_self_serve = [o for o in top_options if o["approval_type"].startswith("Self-Service")]
    if ready_self_serve:
        best = ready_self_serve[0]
        diagnosis = (
            f"Self-service launch available: {best['gpu_display']} in {best['zone']} "
            f"via {best['consumption_path']} (On-Demand free: {best['quota_od_free']:g}, Spot free: {best['quota_spot_free']:g})."
        )
    elif top_options:
        diagnosis = (
            f"No immediate self-service quota found for {gpu_count}x {primary_spec.display_name} "
            f"under geo={geo_constraint}. Google approval (Quota Uplift / Future Reservation) required—use the GTM Escalation JSON below."
        )
    else:
        diagnosis = f"No zones found offering {primary_spec.display_name} under geo={geo_constraint}."

    escalation_bundle = {
        "project_id": project_id,
        "requested_gpu": gpu_type,
        "gpu_count": gpu_count,
        "geo_constraint": geo_constraint,
        "gcs_bucket_region": gcs_bucket_region,
        "stockout_zones_48h": stockouts,
        "candidate_regions": sorted({o["region"] for o in top_options[:5]}),
        "notes": "Auto-generated by GCP Capacity Hunter MCP for Google Cloud Account Team capacity intake.",
    }

    return {
        "project_id": project_id,
        "requested": {
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "consumption_model": consumption_model,
            "geo_constraint": geo_constraint,
            "allow_fallback": allow_fallback,
            "gcs_bucket_region": gcs_bucket_region,
        },
        "diagnosis": diagnosis,
        "total_candidates_evaluated": len(options),
        "top_options": top_options,
        "gtm_escalation_json": escalation_bundle,
    }
