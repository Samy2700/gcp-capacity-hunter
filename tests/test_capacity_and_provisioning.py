from concurrent.futures import TimeoutError as FuturesTimeoutError
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from google.api_core.exceptions import GoogleAPIError, NotFound
import pytest

from gpu_hunter_mcp import gcp_collector, mcp_server, provisioner
from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, CURRENT_CALL_SOURCE
from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape
from gpu_hunter_mcp.web_app import app


class _FakeOp:
    def __init__(self, name: str = "op-123", exc: Exception | None = None) -> None:
        self.name = name
        self._exc = exc
        self.waited_timeout: int | None = None

    def result(self, timeout: int | None = None) -> None:
        self.waited_timeout = timeout
        if self._exc is not None:
            raise self._exc


class _InMemoryReqStore:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.hunts: list[dict[str, Any]] = []

    def save_hunt(self, hunt_result: dict[str, Any]) -> str:
        hid = f"hunt-{len(self.hunts) + 1}"
        self.hunts.append({"hunt_id": hid, **hunt_result})
        return hid

    def create_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        rid = f"req-{len(self.docs) + 1}"
        doc = {"request_id": rid, **payload}
        self.docs[rid] = dict(doc)
        return dict(doc)

    def get_request(self, request_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        doc = self.docs.get(request_id)
        if not doc:
            return None
        if owner_email and doc.get("owner_email", "").lower() != owner_email.lower():
            raise PermissionError("belongs to a different user")
        return dict(doc)

    def claim_for_provisioning(self, request_id: str, owner_email: str) -> dict[str, Any]:
        doc = self.get_request(request_id, owner_email=owner_email)
        assert doc is not None
        if doc["status"] != "AWAITING_APPROVAL":
            raise ValueError(f"Cannot approve from {doc['status']}")
        self.docs[request_id]["status"] = "PROVISIONING"
        return dict(self.docs[request_id])

    def update_request_status(self, request_id: str, status: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        self.docs[request_id]["status"] = status
        if extra:
            self.docs[request_id].update(extra)
        return dict(self.docs[request_id])

    def delete_request(self, request_id: str, owner_email: str | None = None) -> bool:
        self.get_request(request_id, owner_email=owner_email)
        return self.docs.pop(request_id, None) is not None


def test_resolve_machine_shape_all_families() -> None:
    # Exact single-VM sizing
    assert resolve_machine_shape(GPU_CATALOG["nvidia-l4"], 4).machine_type == "g2-standard-48"
    assert resolve_machine_shape(GPU_CATALOG["nvidia-l4"], 8).machine_type == "g2-standard-96"
    assert resolve_machine_shape(GPU_CATALOG["nvidia-h100-80gb"], 2).machine_type == "a3-highgpu-2g"
    assert resolve_machine_shape(GPU_CATALOG["nvidia-a100-80gb"], 4).machine_type == "a2-ultragpu-4g"
    assert resolve_machine_shape(GPU_CATALOG["nvidia-tesla-a100"], 16).machine_type == "a2-megagpu-16g"
    assert resolve_machine_shape(GPU_CATALOG["nvidia-tesla-t4"], 4).machine_type == "n1-standard-16"

    # Rounding up to valid shape
    l4_3 = resolve_machine_shape(GPU_CATALOG["nvidia-l4"], 3)
    assert (l4_3.machine_type, l4_3.gpus_per_vm, l4_3.vm_count, l4_3.total_gpus) == ("g2-standard-48", 4, 1, 4)
    assert l4_3.sizing_note and "Rounded up from 3 to 4" in l4_3.sizing_note

    # Fixed 8-GPU nodes (B200 / H200 / H100 Mega)
    for slug, expected_mt in (
        ("nvidia-b200", "a4-highgpu-8g"),
        ("nvidia-h200-141gb", "a3-ultragpu-8g"),
        ("nvidia-h100-mega-80gb", "a3-megagpu-8g"),
    ):
        s1 = resolve_machine_shape(GPU_CATALOG[slug], 1)
        assert (s1.machine_type, s1.vm_count, s1.total_gpus) == (expected_mt, 1, 8)
        s24 = resolve_machine_shape(GPU_CATALOG[slug], 24)
        assert (s24.machine_type, s24.vm_count, s24.total_gpus) == (expected_mt, 3, 24)

    # Multi-VM single instance rejected cleanly
    with pytest.raises(ValueError, match="supports at most 8 GPUs"):
        provisioner.build_instance_payload("proj", "us-central1-a", "nvidia-l4", 16, "SPOT")


def test_run_gpu_hunt_enriches_spot_capacity_advisor_and_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_regions = [
        SimpleNamespace(
            name="europe-west1",
            quotas=[
                SimpleNamespace(metric="NVIDIA_L4_GPUS", limit=0, usage=0),
                SimpleNamespace(metric="PREEMPTIBLE_NVIDIA_L4_GPUS", limit=8, usage=0),
            ],
        )
    ]

    class _FakeRegionsClient:
        def list(self, project: str):
            return fake_regions

    class _FakeAccelClient:
        def aggregated_list(self, request: Any):
            return [
                ("zones/europe-west1-b", SimpleNamespace(accelerator_types=[SimpleNamespace(name="nvidia-l4")])),
                ("zones/europe-west1-c", SimpleNamespace(accelerator_types=[SimpleNamespace(name="nvidia-l4")])),
            ]

    monkeypatch.setattr(gcp_collector.compute_v1, "RegionsClient", _FakeRegionsClient)
    monkeypatch.setattr(gcp_collector.compute_v1, "AcceleratorTypesClient", _FakeAccelClient)
    monkeypatch.setattr(gcp_collector, "_fetch_stockouts_by_zone", lambda project_id: {})
    monkeypatch.setattr(gcp_collector, "_fetch_idle_reservations", lambda project_id: {})
    monkeypatch.setattr(
        gcp_collector,
        "_fetch_spot_capacity_advice",
        lambda project_id, tasks: (
            {
                "europe-west1-b:nvidia-l4": {"obtainability": 0.9, "estimated_uptime": "3600s"},
                "europe-west1-c:nvidia-l4": {"obtainability": 0.1, "estimated_uptime": "60s"},
            },
            1,
        ),
    )

    res = gcp_collector.run_gpu_hunt(
        project_id="demo-proj",
        gpu_type="nvidia-l4",
        gpu_count=4,
        consumption_model="SPOT",
        geo_constraint="EU",
        allow_fallback=False,
    )
    assert res["spot_advisor_summary"] == {"regions_probed": 1, "zones_scored": 2}
    top = res["top_options"]
    assert len(top) == 2
    assert top[0]["zone"] == "europe-west1-b"
    assert top[0]["machine_type"] == "g2-standard-48"
    assert top[0]["spot_obtainability"] == 0.9
    assert top[0]["spot_estimated_uptime"] == "3600s"
    assert top[0]["score"] > top[1]["score"]
    assert "--machine-type=g2-standard-48" in top[0]["cli_command"]
    assert "--maintenance-policy=TERMINATE" in top[0]["cli_command"]


def test_run_calendar_mode_check_windows_and_graceful_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeAdviceClientOK:
        def calendar_mode(self, request: Any):
            item = SimpleNamespace(
                location="zones/europe-west1-b",
                start_time="2026-12-20T00:00:00Z",
                end_time="2026-12-27T00:00:00Z",
                recommendation_type="RECOMMENDED",
                other_locations={},
            )
            return SimpleNamespace(recommendations=[SimpleNamespace(recommendations_per_spec={"spec": item})])

    monkeypatch.setattr(gcp_collector.compute_v1, "AdviceClient", _FakeAdviceClientOK)
    ok_res = gcp_collector.run_calendar_mode_check(
        project_id="demo-proj",
        gpu_type="nvidia-b200",
        gpu_count=16,
        region="europe-west1",
        min_duration_days=1,
        max_duration_days=7,
    )
    assert ok_res["machine_type"] == "a4-highgpu-8g"
    assert ok_res["vm_count"] == 2
    assert ok_res["results"][0]["status"] == "available"
    win = ok_res["results"][0]["windows"][0]
    assert win["zone"] == "europe-west1-b"
    assert "--total-count=2 --machine-type=a4-highgpu-8g" in win["future_reservation_cli"]

    # Graceful 403 handling
    class _FakeAdviceClient403:
        def calendar_mode(self, request: Any):
            raise GoogleAPIError("403 Required 'compute.advice.calendarMode' permission")

    monkeypatch.setattr(gcp_collector.compute_v1, "AdviceClient", _FakeAdviceClient403)
    err_res = gcp_collector.run_calendar_mode_check(
        project_id="demo-proj",
        gpu_type="nvidia-h100-80gb",
        gpu_count=8,
        region="us-central1",
    )
    assert err_res["results"][0]["status"] == "permission_required"
    assert "gcloud compute advice calendar-mode" in err_res["results"][0]["advice_cli"]

    # Rejects unsupported SKU cleanly
    with pytest.raises(ValueError, match="Calendar Mode is only supported"):
        gcp_collector.run_calendar_mode_check(project_id="demo-proj", gpu_type="nvidia-l4", region="europe-west1")


def test_provisioner_rejects_invalid_reservation_and_polls_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="Reservations only support provisioning_model='ON_DEMAND'"):
        provisioner.build_provisioning_proposal(
            project_id="demo-proj",
            zone="europe-west1-b",
            gpu_type="nvidia-l4",
            gpu_count=1,
            provisioning_model="SPOT",
            resource_kind="RESERVATION",
            owner_email="alice@example.com",
        )

    doc = {
        "project_id": "demo-proj",
        "zone": "europe-west1-b",
        "resource_kind": "VM_INSTANCE",
        "gcp_resource_name": "gpu-hunter-l4-abc123",
        "gcp_payload": provisioner.build_instance_payload("demo-proj", "europe-west1-b", "nvidia-l4", 2, "SPOT", instance_name="gpu-hunter-l4-abc123"),
    }

    # 1. Stockout failure during op.result() -> FAILED (not falsely PROVISIONED!)
    class _StockoutInstancesClient:
        def insert(self, **kwargs: Any):
            return _FakeOp("op-fail", exc=GoogleAPIError("ZONE_RESOURCE_POOL_EXHAUSTED"))

    monkeypatch.setattr(provisioner.compute_v1, "InstancesClient", _StockoutInstancesClient)
    failed = provisioner.execute_gcp_provisioning(doc, wait_timeout_seconds=10)
    assert failed["ok"] is False
    assert failed["status"] == "FAILED"
    assert "ZONE_RESOURCE_POOL_EXHAUSTED" in failed["error"]

    # 2. Timeout during op.result() -> PROVISIONING (pending=True)
    class _SlowInstancesClient:
        def insert(self, **kwargs: Any):
            return _FakeOp("op-slow", exc=FuturesTimeoutError())

        def delete(self, **kwargs: Any):
            return _FakeOp("op-del")

    monkeypatch.setattr(provisioner.compute_v1, "InstancesClient", _SlowInstancesClient)
    pending = provisioner.execute_gcp_provisioning(doc, wait_timeout_seconds=5)
    assert pending["ok"] is True
    assert pending["status"] == "PROVISIONING"
    assert pending["pending"] is True

    # 3. delete_gcp_resource cleans up PROVISIONING records too
    td = provisioner.delete_gcp_resource({**doc, "status": "PROVISIONING"})
    assert td["gcp_deleted"] is True

    # 4. Already-deleted resource returns gcp_deleted=True
    class _NotFoundInstancesClient:
        def delete(self, **kwargs: Any):
            raise NotFound("gone")

    monkeypatch.setattr(provisioner.compute_v1, "InstancesClient", _NotFoundInstancesClient)
    td_nf = provisioner.delete_gcp_resource({**doc, "status": "PROVISIONED"})
    assert td_nf["gcp_deleted"] is True


def test_mcp_default_project_id_and_chat_approval_guardrails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "default-auto-proj")
    monkeypatch.setenv("ALLOW_CHAT_APPROVAL", "true")

    store = _InMemoryReqStore()
    monkeypatch.setattr(mcp_server, "_store", store)
    monkeypatch.setattr(
        provisioner,
        "resolve_network_interface",
        lambda project_id, region: {"network": "global/networks/default"},
    )
    monkeypatch.setattr(
        provisioner,
        "run_gpu_hunt",
        lambda **kwargs: {
            "all_options": [{"zone": "europe-west1-b", "score": 90}],
            "top_options": [],
        },
    )

    email_tok = CURRENT_AUTH_EMAIL.set("alice@example.com")
    src_tok = CURRENT_CALL_SOURCE.set("mcp_client")
    try:
        # Propose without passing project_id -> auto-uses GOOGLE_CLOUD_PROJECT
        created = mcp_server.propose_gpu_provisioning(
            zone="europe-west1-b",
            gpu_type="nvidia-b200",
            gpu_count=1,
            provisioning_model="SPOT",
            resource_kind="VM_INSTANCE",
        )
        assert created["project_id"] == "default-auto-proj"
        assert created["machine_type"] == "a4-highgpu-8g"
        assert created["gpu_count"] == 8
        assert created["est_hourly_usd"] == round(GPU_CATALOG["nvidia-b200"].hourly_spot_usd * 8, 2)
        assert created["zone_check"] == {"zone": "europe-west1-b", "score": 90}

        # Chat approval WITHOUT confirm_resource_name -> blocked with confirmation_required
        req_id = created["request_id"]
        res_need_confirm = mcp_server.approve_gpu_request(request_id=req_id)
        assert res_need_confirm["approved"] is False
        assert res_need_confirm["confirmation_required"] is True
        assert res_need_confirm["expected_resource_name"] == created["gcp_resource_name"]
        assert store.docs[req_id]["status"] == "AWAITING_APPROVAL"

        # Chat approval when ALLOW_CHAT_APPROVAL=false -> blocked by org policy
        monkeypatch.setenv("ALLOW_CHAT_APPROVAL", "false")
        res_locked = mcp_server.approve_gpu_request(
            request_id=req_id,
            confirm_resource_name=created["gcp_resource_name"],
        )
        assert res_locked["approved"] is False
        assert "ALLOW_CHAT_APPROVAL=false" in res_locked["error"]
        assert store.docs[req_id]["status"] == "AWAITING_APPROVAL"

        # Chat approval WITH matching confirm_resource_name when allowed -> succeeds
        monkeypatch.setenv("ALLOW_CHAT_APPROVAL", "true")
        monkeypatch.setattr(
            mcp_server,
            "execute_gcp_provisioning",
            lambda claimed: {
                "ok": True,
                "status": "PROVISIONED",
                "pending": False,
                "operation_name": "op-ok",
                "gcp_resource_name": claimed["gcp_resource_name"],
            },
        )
        res_ok = mcp_server.approve_gpu_request(
            request_id=req_id,
            confirm_resource_name=created["gcp_resource_name"],
        )
        assert res_ok["approved"] is True
        assert res_ok["status"] == "PROVISIONED"
        assert store.docs[req_id]["status"] == "PROVISIONED"
    finally:
        CURRENT_CALL_SOURCE.reset(src_tok)
        CURRENT_AUTH_EMAIL.reset(email_tok)


def test_vertex_chat_opt_in_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENABLE_VERTEX_CHAT", raising=False)
    monkeypatch.delenv("MCP_AUTH_MODE", raising=False)
    client = TestClient(app)
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["vertex_chat_enabled"] is False

    chat = client.post("/api/chat", json={"message": "Find H100 GPUs"})
    assert chat.status_code == 503
    assert "--with-vertex-chat" in chat.json()["detail"]
