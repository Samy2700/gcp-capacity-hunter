from types import SimpleNamespace
from typing import Any

import pytest

from gpu_hunter_mcp import gcp_collector, local_mcp, pricing, provisioner
from gpu_hunter_mcp.catalog import GPU_CATALOG, list_catalog_by_category, resolve_machine_shape


def test_catalog_includes_cloud_tpus_and_large_cpu_memory_shapes() -> None:
    tpus = list_catalog_by_category("TPU")
    assert set(tpus.keys()) == {"tpu-v6e-trillium", "tpu-v5e", "tpu-v5p"}

    v6e_shape = resolve_machine_shape(GPU_CATALOG["tpu-v6e-trillium"], 6)
    assert v6e_shape.machine_type == "v6e-8"
    assert v6e_shape.total_gpus == 8
    assert v6e_shape.tpu_topology == "2x4"
    assert v6e_shape.resource_category == "TPU"

    v5p_shape = resolve_machine_shape(GPU_CATALOG["tpu-v5p"], 8)
    assert v5p_shape.machine_type == "v5p-8"
    assert v5p_shape.tpu_topology == "2x2x1"

    cpus = list_catalog_by_category("CPU_MEM")
    for slug in ("c4-highmem-96", "c3-highcpu-176", "m3-ultramem-128", "m3-megamem-64", "n4-highmem-80"):
        assert slug in cpus

    m3_shape = resolve_machine_shape(GPU_CATALOG["m3-ultramem-128"], 2)
    assert m3_shape.vm_count == 2
    assert m3_shape.vcpus_per_vm == 128
    assert m3_shape.ram_gb_per_vm == 3904


def test_pricing_full_vm_breakdown_and_live_cloud_billing_sku_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    pricing.clear_pricing_cache()

    # 1. Static fallback includes GPU + vCPU + RAM and respects regional multiplier (EU > US)
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")
    h100_spec = GPU_CATALOG["nvidia-h100-80gb"]
    h100_shape = resolve_machine_shape(h100_spec, 8)
    us_cost = pricing.estimate_hourly_cost(h100_spec, h100_shape, region="us-central1", consumption_model="ON_DEMAND")
    eu_cost = pricing.estimate_hourly_cost(h100_spec, h100_shape, region="europe-west4", consumption_model="ON_DEMAND")

    assert us_cost["pricing_source"] == "static_fallback"
    assert us_cost["accelerator_hourly_usd"] > 0
    assert us_cost["vcpu_hourly_usd"] > 0
    assert us_cost["ram_hourly_usd"] > 0
    assert us_cost["total_hourly_usd"] == round(
        us_cost["accelerator_hourly_usd"] + us_cost["vcpu_hourly_usd"] + us_cost["ram_hourly_usd"], 2
    )
    assert eu_cost["total_hourly_usd"] > us_cost["total_hourly_usd"]

    # Cloud TPU bundles host CPU/RAM inside chip SKU
    tpu_spec = GPU_CATALOG["tpu-v6e-trillium"]
    tpu_shape = resolve_machine_shape(tpu_spec, 8)
    tpu_cost = pricing.estimate_hourly_cost(tpu_spec, tpu_shape, region="europe-west4", consumption_model="SPOT")
    assert tpu_cost["vcpu_hourly_usd"] == 0.0
    assert tpu_cost["ram_hourly_usd"] == 0.0
    assert tpu_cost["accelerator_hourly_usd"] == tpu_cost["total_hourly_usd"]

    # Large CPU/Memory has 0 accelerator cost and full vCPU + RAM cost
    m3_spec = GPU_CATALOG["m3-ultramem-128"]
    m3_shape = resolve_machine_shape(m3_spec, 1)
    m3_cost = pricing.estimate_hourly_cost(m3_spec, m3_shape, region="us-central1", consumption_model="ON_DEMAND")
    assert m3_cost["accelerator_hourly_usd"] == 0.0
    assert m3_cost["vcpu_hourly_usd"] > 0
    assert m3_cost["ram_hourly_usd"] > 0
    assert m3_cost["total_hourly_usd"] == round(m3_cost["vcpu_hourly_usd"] + m3_cost["ram_hourly_usd"], 2)

    # 2. Live Cloud Billing Catalog SKU parsing
    monkeypatch.delenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", raising=False)
    fake_skus = [
        {
            "skuId": "SKU-L4-GPU",
            "description": "Nvidia L4 GPU running in Belgium",
            "category": {"usageType": "OnDemand", "resourceGroup": "GPU"},
            "serviceRegions": ["europe-west1"],
            "pricingInfo": [{"pricingExpression": {"tieredRates": [{"unitPrice": {"units": "0", "nanos": 900_000_000}}]}}],
        },
        {
            "skuId": "SKU-G2-CPU",
            "description": "G2 Instance Core running in Belgium",
            "category": {"usageType": "OnDemand", "resourceGroup": "CPU"},
            "serviceRegions": ["europe-west1"],
            "pricingInfo": [{"pricingExpression": {"tieredRates": [{"unitPrice": {"units": "0", "nanos": 40_000_000}}]}}],
        },
        {
            "skuId": "SKU-G2-RAM",
            "description": "G2 Instance Ram running in Belgium",
            "category": {"usageType": "OnDemand", "resourceGroup": "RAM"},
            "serviceRegions": ["europe-west1"],
            "pricingInfo": [{"pricingExpression": {"tieredRates": [{"unitPrice": {"units": "0", "nanos": 5_000_000}}]}}],
        },
    ]
    monkeypatch.setattr(pricing, "_fetch_service_skus", lambda service_id, max_pages=4: fake_skus)

    l4_spec = GPU_CATALOG["nvidia-l4"]
    l4_shape = resolve_machine_shape(l4_spec, 1)  # g2-standard-4: 4 vCPU, 16 GB RAM
    live_cost = pricing.estimate_hourly_cost(l4_spec, l4_shape, region="europe-west1", consumption_model="ON_DEMAND")
    assert live_cost["pricing_source"] == "live_cloud_billing_api"
    assert live_cost["accelerator_hourly_usd"] == 0.90
    assert live_cost["vcpu_hourly_usd"] == 0.16  # 4 * 0.04
    assert live_cost["ram_hourly_usd"] == 0.08  # 16 * 0.005
    assert live_cost["total_hourly_usd"] == 1.14
    assert live_cost["sku_ids"]["accelerator"] == "SKU-L4-GPU"
    assert live_cost["sku_ids"]["vcpu"] == "SKU-G2-CPU"
    assert live_cost["sku_ids"]["ram"] == "SKU-G2-RAM"


def test_run_gpu_hunt_for_cloud_tpu_and_large_cpu_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")

    fake_regions = [
        SimpleNamespace(
            name="europe-west4",
            quotas=[
                SimpleNamespace(metric="M3_CPUS", limit=256.0, usage=0.0),
                SimpleNamespace(metric="PREEMPTIBLE_CPUS", limit=512.0, usage=0.0),
            ],
        )
    ]

    class _FakeRegionsClient:
        def list(self, project: str) -> list[Any]:
            return fake_regions

    class _FakeMachineTypesClient:
        def aggregated_list(self, request: Any) -> list[Any]:
            return [
                ("zones/europe-west4-a", SimpleNamespace(machine_types=[SimpleNamespace(name="m3-ultramem-128")])),
            ]

    monkeypatch.setattr(gcp_collector.compute_v1, "RegionsClient", _FakeRegionsClient)
    monkeypatch.setattr(gcp_collector.compute_v1, "MachineTypesClient", _FakeMachineTypesClient)
    monkeypatch.setattr(gcp_collector, "_fetch_stockouts_by_zone", lambda project_id: {})
    monkeypatch.setattr(gcp_collector, "_fetch_idle_reservations", lambda project_id: {})
    monkeypatch.setattr(gcp_collector, "_fetch_spot_capacity_advice", lambda project_id, tasks: ({}, 0))

    # 1. Cloud TPU v6e Trillium hunt in EU
    tpu_hunt = gcp_collector.run_gpu_hunt(
        project_id="demo-tpu-proj",
        gpu_type="tpu-v6e-trillium",
        gpu_count=8,
        consumption_model="DWS_FLEX_START",
        geo_constraint="EU",
        allow_fallback=False,
    )
    assert len(tpu_hunt["top_options"]) == 1
    opt = tpu_hunt["top_options"][0]
    assert opt["zone"] == "europe-west4-a"
    assert opt["resource_category"] == "TPU"
    assert opt["tpu_topology"] == "2x4"
    assert "gcloud compute tpus queued-resources create" in opt["cli_command"]
    assert "FLEX_START" in opt["cli_command"]
    assert opt["cost_breakdown"]["total_hourly_usd"] == opt["est_hourly_usd"]

    # 2. Large CPU/Memory (M3 UltraMem 128 vCPU, 3.9TB RAM) hunt in EU
    cpu_hunt = gcp_collector.run_gpu_hunt(
        project_id="demo-cpu-proj",
        gpu_type="m3-ultramem-128",
        gpu_count=1,
        consumption_model="ON_DEMAND",
        geo_constraint="EU",
        allow_fallback=False,
    )
    assert len(cpu_hunt["top_options"]) == 1
    c_opt = cpu_hunt["top_options"][0]
    assert c_opt["zone"] == "europe-west4-a"
    assert c_opt["resource_category"] == "CPU_MEM"
    assert c_opt["consumption_path"] == "ON_DEMAND"
    assert c_opt["vcpus_total"] == 128
    assert c_opt["ram_gb_total"] == 3904
    assert "--machine-type=m3-ultramem-128" in c_opt["cli_command"]
    assert "--accelerator" not in c_opt["cli_command"]


def test_tpu_queued_resource_and_cpu_instance_provisioning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")

    # CPU_MEM On-Demand VM uses live migration (MIGRATE) and zero guest_accelerators
    cpu_vm = provisioner.build_instance_payload("p1", "europe-west4-a", "c4-highmem-96", 1, "ON_DEMAND")
    assert cpu_vm["scheduling"]["on_host_maintenance"] == "MIGRATE"
    assert cpu_vm["scheduling"]["automatic_restart"] is True
    assert "guest_accelerators" not in cpu_vm

    # Cloud TPU QueuedResource payload & lifecycle
    qr = provisioner.build_tpu_queued_resource_payload("p1", "europe-west4-a", "tpu-v6e-trillium", 8, "DWS_FLEX_START")
    assert qr["provisioningModel"] == "FLEX_START"
    assert qr["tpu"]["nodeSpec"][0]["node"]["acceleratorType"] == "v6e-8"
    assert qr["tpu"]["nodeSpec"][0]["node"]["runtimeVersion"] == "v2-alpha-tpuv6e"

    monkeypatch.setattr(provisioner, "_get_cloud_platform_token", lambda: "fake-tok")

    class _FakeResp:
        def __init__(self, code: int, body: dict[str, Any]) -> None:
            self.status_code = code
            self._body = body
            self.text = str(body)

        def json(self) -> dict[str, Any]:
            return self._body

    monkeypatch.setattr(
        provisioner.httpx,
        "post",
        lambda url, headers=None, json=None, timeout=30: _FakeResp(200, {"name": "projects/p1/locations/europe-west4-a/operations/op-tpu-1"}),
    )
    exec_res = provisioner.execute_gcp_provisioning(
        {
            "project_id": "p1",
            "zone": "europe-west4-a",
            "resource_kind": "TPU_QUEUED_RESOURCE",
            "gcp_payload": qr,
        }
    )
    assert exec_res["ok"] is True
    assert exec_res["status"] == "PROVISIONING"

    monkeypatch.setattr(
        provisioner.httpx,
        "get",
        lambda url, headers=None, timeout=20: _FakeResp(200, {"state": {"state": "ACTIVE"}}),
    )
    sync_res = provisioner.sync_gcp_operation_status(
        {
            "status": "PROVISIONING",
            "project_id": "p1",
            "zone": "europe-west4-a",
            "resource_kind": "TPU_QUEUED_RESOURCE",
            "gcp_resource_name": qr["name"],
        }
    )
    assert sync_res["updated"] is True
    assert sync_res["status"] == "PROVISIONED"


def test_advisor_recommends_tpus_and_large_cpu_memory_with_cost_breakdown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")

    # LLM fine-tuning includes Cloud TPUs alongside GPUs and reports full cost breakdown
    ai_rec = local_mcp.recommend_gpu_architecture(
        workload_type="lora",
        model_params_b=70.0,
        precision="bf16",
        max_hourly_usd=40.0,
        duration_hours=72,
        geo_constraint="EU",
        include_tpus=True,
    )
    categories = {r["resource_category"] for r in ai_rec["recommendations"]}
    assert "TPU" in categories
    assert all("cost_breakdown_ondemand" in r for r in ai_rec["recommendations"])

    # High-memory SAP/analytics workload recommends Large CPU/RAM shapes (e.g. M3 UltraMem)
    sap_rec = local_mcp.recommend_gpu_architecture(
        workload_type="sap",
        min_ram_gb=2000,
        duration_hours=24,
        geo_constraint="EU",
        sla_priority="production",
    )
    assert len(sap_rec["recommendations"]) >= 1
    assert all(r["resource_category"] == "CPU_MEM" for r in sap_rec["recommendations"])
    assert any(r["gpu_type"] == "m3-ultramem-128" for r in sap_rec["recommendations"])
