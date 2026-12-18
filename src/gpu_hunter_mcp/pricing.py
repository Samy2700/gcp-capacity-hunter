"""
Live GCP Cloud Billing Catalog SKU Pricing Engine (100% Python 3 Stdlib).

Calculates true total hourly VM / TPU cost = Accelerator SKU + vCPU SKU + RAM SKU
for any region and consumption model (ON_DEMAND, SPOT, DWS_FLEX_START, RESERVATION):

1. Queries the GCP Cloud Billing Catalog API (`cloudbilling.googleapis.com/v1`)
   for Compute Engine (`6F81-5844-456A`) and Cloud TPU (`E000-3F24-B8AA`) SKUs,
   caching normalized SKU rates in memory for 6 hours.
2. Gracefully falls back to accurate per-family static rates (with regional
   multipliers and full vCPU + RAM breakdown) whenever offline, throttled, or
   when `CAPACITY_HUNTER_DISABLE_LIVE_PRICING=1`.
"""

import json
import os
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from gpu_hunter_mcp.catalog import GPUSpec, MachineShape

COMPUTE_SERVICE_ID = "6F81-5844-456A"
TPU_SERVICE_ID = "E000-3F24-B8AA"
BILLING_CATALOG_BASE = "https://cloudbilling.googleapis.com/v1"
CACHE_TTL_SECONDS = 6 * 3600

# Base US-Central1 static fallback vCPU ($/vCPU-hr) and RAM ($/GB-hr) rates by machine series
_STATIC_HOST_RATES_US: dict[str, tuple[float, float]] = {
    # (ondemand_vcpu_usd, ondemand_ram_gb_usd)
    "a4-highgpu": (0.0450, 0.0050),
    "a3-ultragpu": (0.0420, 0.0048),
    "a3-megagpu": (0.0390, 0.0044),
    "a3-highgpu": (0.0360, 0.0042),
    "a2-ultragpu": (0.0316, 0.0042),
    "a2-highgpu": (0.0316, 0.0042),
    "g2-standard": (0.0332, 0.0044),
    "n1-standard": (0.0316, 0.0042),
    "c4-highmem": (0.0365, 0.0049),
    "c3-highcpu": (0.0342, 0.0046),
    "m3-ultramem": (0.0560, 0.0058),
    "m3-megamem": (0.0520, 0.0056),
    "n4-highmem": (0.0310, 0.0042),
}

_SPOT_DISCOUNT_BY_CATEGORY: dict[str, float] = {
    "GPU": 0.35,
    "TPU": 0.30,
    "CPU_MEM": 0.30,
}

_FLEX_START_DISCOUNT = 0.62
_CUD_1YR_DISCOUNT = 0.63
_CUD_3YR_DISCOUNT = 0.45

_CACHE_LOCK = threading.Lock()
# Cache key: service_id -> {"fetched_at": float, "skus": list[dict]}
_SKU_CACHE: dict[str, dict[str, Any]] = {}


def clear_pricing_cache() -> None:
    with _CACHE_LOCK:
        _SKU_CACHE.clear()


def _regional_multiplier(region: str) -> float:
    reg = (region or "us-central1").strip().lower()
    if reg.startswith("us-"):
        return 1.00
    if reg.startswith("northamerica-"):
        return 1.08
    if reg.startswith("europe-"):
        return 1.10
    if reg.startswith(("asia-", "australia-")):
        return 1.14
    if reg.startswith(("southamerica-", "me-", "africa-")):
        return 1.22
    return 1.05


def _get_billing_auth() -> tuple[str | None, str | None]:
    """Returns (api_key, bearer_token). Prefers CLOUD_BILLING_API_KEY, then ADC / gcloud."""
    api_key = os.getenv("CLOUD_BILLING_API_KEY", "").strip()
    if api_key:
        return api_key, None
    # Try google.auth if available (Cloud Run SA / local ADC)
    try:
        import google.auth
        from google.auth.transport.requests import Request as GoogleAuthRequest

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not creds.valid or not creds.token:
            creds.refresh(GoogleAuthRequest())
        if creds.token:
            return None, str(creds.token)
    except Exception:
        pass
    # Lightweight gcloud fallback only when explicitly enabled (avoid slowing offline laptops)
    if os.getenv("CAPACITY_HUNTER_USE_GCLOUD_BILLING_TOKEN", "").strip().lower() in ("1", "true", "yes"):
        try:
            tok = subprocess.check_output(
                ["gcloud", "auth", "print-access-token"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            if tok:
                return None, tok
        except Exception:
            pass
    return None, None


def _extract_unit_price_usd(sku: dict[str, Any]) -> float | None:
    pricing_info = sku.get("pricingInfo") or []
    if not pricing_info:
        return None
    expr = pricing_info[0].get("pricingExpression") or {}
    rates = expr.get("tieredRates") or []
    for rate in rates:
        unit_price = rate.get("unitPrice") or {}
        units = float(unit_price.get("units") or 0)
        nanos = float(unit_price.get("nanos") or 0)
        val = units + (nanos / 1_000_000_000.0)
        if val > 0:
            return val
    return None


def _fetch_service_skus(service_id: str, max_pages: int = 4) -> list[dict[str, Any]]:
    """
    Fetches SKUs from GCP Cloud Billing Catalog API with 6h in-memory caching.
    Returns [] cleanly if disabled, unauthenticated, or unreachable.
    """
    if os.getenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "").strip().lower() in ("1", "true", "yes"):
        return []

    now = time.time()
    with _CACHE_LOCK:
        cached = _SKU_CACHE.get(service_id)
        if cached and (now - cached["fetched_at"]) < CACHE_TTL_SECONDS:
            return cached["skus"]

    api_key, bearer = _get_billing_auth()
    if not api_key and not bearer:
        return []

    skus: list[dict[str, Any]] = []
    page_token = ""
    for _ in range(max_pages):
        params: dict[str, str] = {"currencyCode": "USD", "pageSize": "5000"}
        if api_key:
            params["key"] = api_key
        if page_token:
            params["pageToken"] = page_token
        url = f"{BILLING_CATALOG_BASE}/services/{service_id}/skus?{urlencode(params)}"
        headers = {"Accept": "application/json"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        try:
            req = Request(url, headers=headers, method="GET")
            with urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            break
        batch = data.get("skus") or []
        skus.extend(batch)
        page_token = str(data.get("nextPageToken") or "").strip()
        if not page_token:
            break

    if skus:
        with _CACHE_LOCK:
            _SKU_CACHE[service_id] = {"fetched_at": now, "skus": skus}
    return skus


def _match_sku_price(
    skus: list[dict[str, Any]],
    *,
    region: str,
    usage_type: str,
    keywords: tuple[str, ...],
    resource_group: str | None = None,
) -> tuple[float | None, str | None]:
    """Finds the best matching SKU unit price ($/hr) for a region, usageType, and keyword set."""
    if not skus or not keywords:
        return None, None
    reg_lower = (region or "").strip().lower()
    usage_target = usage_type.strip().lower()

    for sku in skus:
        cat = sku.get("category") or {}
        sku_usage = str(cat.get("usageType") or "").strip().lower()
        if usage_target == "preemptible":
            if sku_usage != "preemptible":
                continue
        else:
            if sku_usage != "ondemand":
                continue

        if resource_group:
            sku_rg = str(cat.get("resourceGroup") or "").strip().lower()
            if sku_rg and sku_rg != resource_group.lower():
                continue

        regions = [str(r).lower() for r in (sku.get("serviceRegions") or [])]
        if reg_lower and regions and reg_lower not in regions and "global" not in regions:
            continue

        desc = str(sku.get("description") or "").lower()
        if "commitment" in desc or "cud" in desc or "sole tenancy" in desc:
            continue

        # Match either ALL keywords when >1 and one is 'core'/'ram', or ANY keyword for accelerator aliases
        if "core" in keywords or "ram" in keywords:
            matched = all(k.lower() in desc for k in keywords)
        else:
            matched = any(k.lower() in desc for k in keywords)
        if not matched:
            continue

        price = _extract_unit_price_usd(sku)
        if price is not None and price > 0:
            return price, str(sku.get("skuId") or sku.get("name") or "")

    return None, None


def estimate_hourly_cost(
    spec: GPUSpec,
    shape: MachineShape,
    region: str = "us-central1",
    consumption_model: str = "ON_DEMAND",
    *,
    live_lookup: bool = True,
) -> dict[str, Any]:
    """
    Computes the full hourly USD cost breakdown (Accelerator + vCPU + RAM) for a GCP GPU, TPU, or CPU/RAM shape.
    Uses live Cloud Billing Catalog API SKUs when reachable, falling back seamlessly to regional static rates.
    """
    model = (consumption_model or "ON_DEMAND").strip().upper()
    is_spot = model == "SPOT"
    is_flex = model == "DWS_FLEX_START"
    usage_type = "Preemptible" if is_spot else "OnDemand"
    mult = _regional_multiplier(region)

    vcpus_total = shape.vcpus_per_vm * shape.vm_count
    ram_gb_total = shape.ram_gb_per_vm * shape.vm_count

    sku_ids: dict[str, str] = {}
    live_hits = 0

    accel_unit_rate: float | None = None
    vcpu_unit_rate: float | None = None
    ram_unit_rate: float | None = None

    if live_lookup:
        if spec.resource_category == "TPU":
            tpu_skus = _fetch_service_skus(TPU_SERVICE_ID)
            accel_unit_rate, sku_id = _match_sku_price(
                tpu_skus,
                region=region,
                usage_type=usage_type,
                keywords=spec.billing_accelerator_keywords,
            )
            if accel_unit_rate is not None:
                live_hits += 1
                if sku_id:
                    sku_ids["accelerator"] = sku_id
        else:
            ce_skus = _fetch_service_skus(COMPUTE_SERVICE_ID)
            if spec.resource_category == "GPU" and spec.billing_accelerator_keywords:
                accel_unit_rate, sku_id = _match_sku_price(
                    ce_skus,
                    region=region,
                    usage_type=usage_type,
                    keywords=spec.billing_accelerator_keywords,
                    resource_group="GPU",
                )
                if accel_unit_rate is not None:
                    live_hits += 1
                    if sku_id:
                        sku_ids["accelerator"] = sku_id
            if vcpus_total > 0 and spec.billing_vcpu_keywords:
                vcpu_unit_rate, sku_id = _match_sku_price(
                    ce_skus,
                    region=region,
                    usage_type=usage_type,
                    keywords=spec.billing_vcpu_keywords,
                    resource_group="CPU",
                )
                if vcpu_unit_rate is not None:
                    live_hits += 1
                    if sku_id:
                        sku_ids["vcpu"] = sku_id
            if ram_gb_total > 0 and spec.billing_ram_keywords:
                ram_unit_rate, sku_id = _match_sku_price(
                    ce_skus,
                    region=region,
                    usage_type=usage_type,
                    keywords=spec.billing_ram_keywords,
                    resource_group="RAM",
                )
                if ram_unit_rate is not None:
                    live_hits += 1
                    if sku_id:
                        sku_ids["ram"] = sku_id

    # Compute Accelerator component (GPU or TPU chips)
    if spec.resource_category == "CPU_MEM":
        accel_hourly = 0.0
    else:
        if accel_unit_rate is None:
            base = spec.hourly_spot_usd if is_spot else spec.hourly_ondemand_usd
            accel_unit_rate = base * mult
        if is_flex:
            accel_unit_rate *= _FLEX_START_DISCOUNT
        accel_hourly = round(accel_unit_rate * shape.total_gpus, 2)

    # Compute Host vCPU + RAM components (TPUs bundle host CPU/RAM inside the chip SKU)
    if spec.resource_category == "TPU" or (vcpus_total == 0 and ram_gb_total == 0):
        vcpu_hourly = 0.0
        ram_hourly = 0.0
    else:
        base_vcpu_od, base_ram_od = _STATIC_HOST_RATES_US.get(spec.machine_series, (0.0340, 0.0045))
        spot_factor = _SPOT_DISCOUNT_BY_CATEGORY.get(spec.resource_category, 0.35)
        if vcpu_unit_rate is None:
            vcpu_unit_rate = base_vcpu_od * mult * (spot_factor if is_spot else 1.0)
        if ram_unit_rate is None:
            ram_unit_rate = base_ram_od * mult * (spot_factor if is_spot else 1.0)
        if is_flex:
            vcpu_unit_rate *= _FLEX_START_DISCOUNT
            ram_unit_rate *= _FLEX_START_DISCOUNT
        vcpu_hourly = round(vcpu_unit_rate * vcpus_total, 2)
        ram_hourly = round(ram_unit_rate * ram_gb_total, 2)

    total_hourly = round(accel_hourly + vcpu_hourly + ram_hourly, 2)
    pricing_source = "live_cloud_billing_api" if live_hits > 0 else "static_fallback"

    # Compute On-Demand baseline for 1-Year and 3-Year CUD (Committed Use Discount) comparison
    if is_spot or is_flex:
        base_mult = mult
        if spec.resource_category == "CPU_MEM":
            od_accel = 0.0
        else:
            od_accel = round(spec.hourly_ondemand_usd * base_mult * shape.total_gpus, 2)
        if spec.resource_category == "TPU" or (vcpus_total == 0 and ram_gb_total == 0):
            od_host = 0.0
        else:
            b_vcpu, b_ram = _STATIC_HOST_RATES_US.get(spec.machine_series, (0.0340, 0.0045))
            od_host = round((b_vcpu * vcpus_total + b_ram * ram_gb_total) * base_mult, 2)
        od_baseline = round(od_accel + od_host, 2)
    else:
        od_baseline = total_hourly

    cud_1yr_hourly = round(od_baseline * _CUD_1YR_DISCOUNT, 2)
    cud_3yr_hourly = round(od_baseline * _CUD_3YR_DISCOUNT, 2)

    return {
        "total_hourly_usd": total_hourly,
        "accelerator_hourly_usd": accel_hourly,
        "vcpu_hourly_usd": vcpu_hourly,
        "ram_hourly_usd": ram_hourly,
        "cud_1yr_hourly_usd": cud_1yr_hourly,
        "cud_3yr_hourly_usd": cud_3yr_hourly,
        "vcpus_total": vcpus_total,
        "ram_gb_total": ram_gb_total,
        "region": region,
        "consumption_model": model,
        "pricing_source": pricing_source,
        "currency": "USD",
        "sku_ids": sku_ids,
    }
