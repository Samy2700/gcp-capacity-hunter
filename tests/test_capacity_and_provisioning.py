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
        doc = {"request_id": rid, "status": "AWAITING_APPROVAL", **payload}
        self.docs[rid] = dict(doc)
        return dict(doc)

    def list_requests(self, owner_email: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        items = [
            dict(d)
            for d in self.docs.values()
            if not owner_email or d.get("owner_email", "").lower() == owner_email.lower()
        ]
        return items[:limit]

    def get_request(self, request_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        doc = self.docs.get(request_id)
        if not doc:
            return None
        if owner_email and doc.get("owner_email", "").lower() != owner_email.lower():
            raise PermissionError("belongs to a different user")
        return dict(doc)

    def claim_for_provisioning(
        self,
        request_id: str,
        owner_email: str,
        call_source: str = "web_ui",
    ) -> dict[str, Any]:
        doc = self.get_request(request_id, owner_email=owner_email)
        assert doc is not None
        if doc["status"] != "AWAITING_APPROVAL":
            raise ValueError(f"Cannot approve from {doc['status']}")
        self.docs[request_id]["status"] = "PROVISIONING"
        self.docs[request_id]["approval_source"] = call_source
        return dict(self.docs[request_id])

    def update_request_status(
        self,
        request_id: str,
        status: str,
        extra: dict[str, Any] | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        self.docs[request_id]["status"] = status
        if extra:
            self.docs[request_id].update(extra)
        history = list(self.docs[request_id].get("status_history") or [])
        history.append({"status": status, "actor": actor, "note": note})
        self.docs[request_id]["status_history"] = history
        return dict(self.docs[request_id])

    def decline_request(self, request_id: str, owner_email: str, reason: str = "") -> dict[str, Any]:
        doc = self.get_request(request_id, owner_email=owner_email)
        if not doc:
            raise KeyError(request_id)
        if doc["status"] != "AWAITING_APPROVAL":
            raise ValueError(f"Cannot decline from {doc['status']}")
        extra = {"declined_by": owner_email}
        if reason.strip():
            extra["decline_reason"] = reason.strip()
        return self.update_request_status(request_id, "DECLINED", extra=extra, actor=owner_email, note=reason.strip())

    def delete_request(self, request_id: str, owner_email: str | None = None) -> bool:
        self.get_request(request_id, owner_email=owner_email)
        return self.docs.pop(request_id, None) is not None

    def delete_hunt(self, hunt_id: str) -> bool:
        before = len(self.hunts)
        self.hunts = [h for h in self.hunts if h.get("hunt_id") != hunt_id]
        return len(self.hunts) < before

    def cleanup_finished_requests(self, owner_email: str) -> int:
        to_delete = [
            rid
            for rid, d in self.docs.items()
            if d.get("owner_email", "").lower() == owner_email.lower()
            and d.get("status") in ("DECLINED", "FAILED")
        ]
        for rid in to_delete:
            self.docs.pop(rid, None)
        return len(to_delete)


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
        assert created["est_hourly_usd"] == created["cost_breakdown"]["total_hourly_usd"]
        assert created["cost_breakdown"]["vcpu_hourly_usd"] > 0
        assert created["cost_breakdown"]["ram_hourly_usd"] > 0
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


def test_firestore_store_summary_history_cleanup_and_delete_hunt() -> None:
    from gpu_hunter_mcp.firestore_store import FirestoreStore, summarize_requests

    collections: dict[str, dict[str, dict[str, Any]]] = {}

    class _FakeSnap:
        def __init__(self, doc_id: str, data: dict[str, Any] | None) -> None:
            self.id = doc_id
            self._data = dict(data) if data is not None else None
            self.exists = data is not None

        def to_dict(self) -> dict[str, Any]:
            return dict(self._data or {})

    class _FakeDocRef:
        def __init__(self, col_name: str, doc_id: str) -> None:
            self._col = collections.setdefault(col_name, {})
            self._id = doc_id

        def set(self, doc: dict[str, Any]) -> None:
            self._col[self._id] = dict(doc)

        def get(self, transaction: Any = None) -> _FakeSnap:  # noqa: ARG002
            return _FakeSnap(self._id, self._col.get(self._id))

        def update(self, updates: dict[str, Any]) -> None:
            self._col[self._id].update(updates)

        def delete(self) -> None:
            self._col.pop(self._id, None)

    class _FakeQuery:
        def __init__(self, col_name: str, field: str, op: str, value: Any) -> None:
            self._col_name = col_name
            self._field = field
            self._op = op
            self._value = value

        def stream(self) -> list[_FakeSnap]:
            col = collections.get(self._col_name, {})
            out: list[_FakeSnap] = []
            for doc_id, d in col.items():
                if self._op == "==" and d.get(self._field) == self._value:
                    out.append(_FakeSnap(doc_id, d))
            return out

    class _FakeCollection:
        def __init__(self, col_name: str) -> None:
            self._col_name = col_name
            collections.setdefault(col_name, {})

        def document(self, doc_id: str) -> _FakeDocRef:
            return _FakeDocRef(self._col_name, doc_id)

        def where(self, field: str, op: str, value: Any) -> _FakeQuery:
            return _FakeQuery(self._col_name, field, op, value)

    class _FakeClient:
        def collection(self, name: str) -> _FakeCollection:
            return _FakeCollection(name)

        def transaction(self) -> Any:
            return object()

    store = FirestoreStore(project_id="proj-test", database="gcp-capacity-hunter", client=_FakeClient())
    hunt_id = store.save_hunt({"project_id": "proj-test", "gpu_type": "nvidia-l4", "region": "europe-west1", "candidates": []})
    assert store.delete_hunt(hunt_id) is True
    assert store.delete_hunt(hunt_id) is False

    req_decline = store.create_request(
        {
            "owner_email": "alice@example.com",
            "project_id": "proj-test",
            "zone": "europe-west1-b",
            "gpu_type": "nvidia-l4",
            "gpu_count": 2,
            "estimated_hourly_usd": 1.4,
            "gcp_resource_name": "vm-decline",
        }
    )
    assert len(req_decline["status_history"]) == 1
    assert req_decline["status_history"][0]["status"] == "AWAITING_APPROVAL"

    declined = store.decline_request(req_decline["request_id"], "alice@example.com", reason="Switched to H100")
    assert declined["status"] == "DECLINED"
    assert declined["decline_reason"] == "Switched to H100"
    assert declined["status_history"][-1]["note"] == "Switched to H100"

    req_live = store.create_request(
        {
            "owner_email": "alice@example.com",
            "project_id": "proj-test",
            "zone": "europe-west1-b",
            "gpu_type": "nvidia-l4",
            "gpu_count": 4,
            "estimated_hourly_usd": 2.8,
            "gcp_resource_name": "vm-live",
        }
    )
    store.update_request_status(req_live["request_id"], "PROVISIONED", actor="alice@example.com", note="Done")

    req_other = store.create_request(
        {
            "owner_email": "bob@example.com",
            "project_id": "proj-test",
            "zone": "europe-west1-b",
            "gpu_type": "nvidia-l4",
            "gpu_count": 1,
            "estimated_hourly_usd": 0.7,
            "gcp_resource_name": "vm-bob",
        }
    )
    store.decline_request(req_other["request_id"], "bob@example.com", reason="Bob declined")

    alice_items = store.list_requests(owner_email="alice@example.com")
    summary = summarize_requests(alice_items)
    assert summary["total"] == 2
    assert summary["declined"] == 1
    assert summary["provisioned"] == 1
    assert summary["live_gpus"] == 4
    assert summary["live_hourly_usd"] == 2.8

    assert store.cleanup_finished_requests("alice@example.com") == 1
    remaining_alice = store.list_requests(owner_email="alice@example.com")
    assert [r["request_id"] for r in remaining_alice] == [req_live["request_id"]]
    # Bob's declined record remains untouched
    assert len(store.list_requests(owner_email="bob@example.com")) == 1


def test_sync_gcp_operation_status_and_dashboard_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_AUTH_MODE", raising=False)
    store = _InMemoryReqStore()
    monkeypatch.setattr("gpu_hunter_mcp.mcp_server.get_firestore_store", lambda: store)
    monkeypatch.setattr("gpu_hunter_mcp.web_app.get_firestore_store", lambda: store)

    # 1. ZoneOperationsClient reports DONE -> PROVISIONED
    class _DoneOp:
        status = "DONE"
        error = None

    monkeypatch.setattr(
        provisioner.compute_v1,
        "ZoneOperationsClient",
        lambda: SimpleNamespace(get=lambda **_kw: _DoneOp()),
    )
    res_done = provisioner.sync_gcp_operation_status(
        {
            "status": "PROVISIONING",
            "project_id": "proj-sync",
            "zone": "europe-west1-b",
            "operation_name": "operation-123",
            "gcp_resource_name": "vm-sync",
            "resource_kind": "VM_INSTANCE",
        }
    )
    assert res_done["updated"] is True
    assert res_done["status"] == "PROVISIONED"

    # 2. ZoneOperationsClient reports error -> FAILED
    class _ErrOp:
        status = "DONE"
        error = SimpleNamespace(errors=[SimpleNamespace(code="ZONE_RESOURCE_POOL_EXHAUSTED", message="Stockout")])

    monkeypatch.setattr(
        provisioner.compute_v1,
        "ZoneOperationsClient",
        lambda: SimpleNamespace(get=lambda **_kw: _ErrOp()),
    )
    res_err = provisioner.sync_gcp_operation_status(
        {
            "status": "PROVISIONING",
            "project_id": "proj-sync",
            "zone": "europe-west1-b",
            "operation_name": "operation-456",
            "gcp_resource_name": "vm-sync",
            "resource_kind": "VM_INSTANCE",
        }
    )
    assert res_err["updated"] is True
    assert res_err["status"] == "FAILED"
    assert "Stockout" in res_err["error"]

    client = TestClient(app)
    me = client.get("/api/me")
    assert me.status_code == 200
    assert "vertex_chat_enabled" not in me.json()
    default_owner = me.json()["email"]

    # 3. Web Dashboard API routes: /api/me, /api/requests, /api/requests/{id}/sync, /api/requests/cleanup, /api/hunts/{id}
    hunt_id = store.save_hunt({"project_id": "proj-sync", "gpu_type": "nvidia-l4", "region": "europe-west1"})
    req = store.create_request(
        {
            "owner_email": default_owner,
            "project_id": "proj-sync",
            "zone": "europe-west1-b",
            "gpu_type": "nvidia-l4",
            "gpu_count": 1,
            "est_hourly_usd": 0.7,
            "gcp_resource_name": "vm-api-sync",
            "operation_name": "operation-123",
            "status": "PROVISIONING",
        }
    )
    monkeypatch.setattr(
        provisioner.compute_v1,
        "ZoneOperationsClient",
        lambda: SimpleNamespace(get=lambda **_kw: _DoneOp()),
    )

    sync_resp = client.post(f"/api/requests/{req['request_id']}/sync")
    assert sync_resp.status_code == 200
    assert sync_resp.json()["updated"] is True
    assert sync_resp.json()["request"]["status"] == "PROVISIONED"

    # 4. In-process bridge delegation to exercise /api/requests and /api/requests/{id}/decline cleanly
    async def _fake_call_mcp_tool(tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        fn = getattr(mcp_server, tool_name)
        return fn(**(arguments or {}))

    monkeypatch.setattr("gpu_hunter_mcp.web_app.call_mcp_tool", _fake_call_mcp_tool)

    # Declined item gets cleaned up, provisioned item remains
    dec_req = store.create_request(
        {
            "owner_email": default_owner,
            "project_id": "proj-sync",
            "zone": "europe-west1-b",
            "gpu_type": "nvidia-l4",
            "gpu_count": 1,
            "est_hourly_usd": 0.7,
            "gcp_resource_name": "vm-api-dec",
        }
    )
    dec_resp = client.post(
        f"/api/requests/{dec_req['request_id']}/decline",
        json={"reason": "No longer needed"},
    )
    assert dec_resp.status_code == 200
    assert dec_resp.json()["result"]["declined"] is True
    assert dec_resp.json()["result"]["request"]["status"] == "DECLINED"
    assert dec_resp.json()["result"]["request"]["decline_reason"] == "No longer needed"

    reqs_resp = client.get("/api/requests")
    assert reqs_resp.status_code == 200
    assert reqs_resp.json()["summary"]["provisioned"] == 1
    assert reqs_resp.json()["summary"]["declined"] == 1

    clean_resp = client.post("/api/requests/cleanup")
    assert clean_resp.status_code == 200
    assert clean_resp.json()["deleted_count"] == 1

    del_hunt = client.delete(f"/api/hunts/{hunt_id}")
    assert del_hunt.status_code == 200
    assert del_hunt.json()["deleted"] is True
