"""Comprehensive unit & integration tests for Capacity Hunter v2 Enterprise Completeness."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from gpu_hunter_mcp import (
    background_worker,
    gcp_collector,
    governance,
    local_mcp,
    mcp_server,
    notifier,
    oauth_provider,
    pricing,
    provisioner,
    vertex_advisor,
    web_app,
)
from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, CURRENT_CALL_SOURCE
from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Sprint 1: Pre-built Image CI, 1-Click Cloud Shell, Direct Remote MCP Template
# ---------------------------------------------------------------------------


def test_sprint1_ci_tutorial_and_remote_mcp_template() -> None:
    ci_file = REPO_ROOT / ".github" / "workflows" / "ci-and-release.yml"
    assert ci_file.is_file()
    ci_text = ci_file.read_text(encoding="utf-8")
    assert "ghcr.io" in ci_text
    assert "pytest" in ci_text
    assert "bash -n deploy.sh" in ci_text

    tutorial = REPO_ROOT / "tutorial.md"
    assert tutorial.is_file()
    assert "--prebuilt-image" in tutorial.read_text(encoding="utf-8")

    remote_tpl = REPO_ROOT / "antigravity-plugin" / "mcp_config.enterprise_remote.json"
    assert remote_tpl.is_file()
    parsed = json.loads(remote_tpl.read_text(encoding="utf-8"))
    srv = parsed["mcpServers"]["capacity-hunter-enterprise"]
    assert srv["transport"] == "streamable-http"
    assert srv["url"].endswith("/mcp")

    deploy_sh = (REPO_ROOT / "deploy.sh").read_text(encoding="utf-8")
    for flag in (
        "--prebuilt-image",
        "--target-projects",
        "--org-max-hourly-usd",
        "--peer-approval-above-usd",
        "--shared-vpc-subnet",
        "--disable-external-ip",
    ):
        assert flag in deploy_sh

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "shell.cloud.google.com/cloudshell/editor" in readme


# ---------------------------------------------------------------------------
# Sprint 1b: Antigravity OAuth 2.1 PKCE Corporate SSO + Automatic Refresh
# ---------------------------------------------------------------------------


def test_local_mcp_oauth_sso_bearer_and_auto_refresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from urllib.error import HTTPError
    import io

    monkeypatch.setenv("CAPACITY_HUNTER_CONFIG_DIR", str(tmp_path))
    local_mcp.save_cloud_config(
        {
            "base_url": "https://gw.example.com",
            "owner_email": "alice@company.com",
            "auth_type": "oauth_sso",
            "oauth_client_id": "cli-123",
            "oauth_access_token": "expired-token",
            "oauth_refresh_token": "rt-old",
        }
    )

    calls: list[dict[str, Any]] = []

    class _FakeResp:
        status = 200

        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 20) -> _FakeResp:
            url = req.full_url
            auth_h = req.get_header("Authorization") or ""
            calls.append({"url": url, "auth": auth_h})
            if url.endswith("/oauth/token"):
                return _FakeResp(json.dumps({"access_token": "fresh-token", "refresh_token": "rt-new"}).encode("utf-8"))
            if auth_h == "Bearer expired-token":
                raise HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b'{"detail":"expired"}'))
            assert auth_h == "Bearer fresh-token"
            return _FakeResp(b'{"result":{"role":"ADMIN"}}')

    monkeypatch.setattr(local_mcp, "build_opener", lambda *a, **kw: _FakeOpener())

    client = local_mcp.CloudAgentClient()
    res = client.request("GET", "/api/governance/status")
    assert res["result"]["role"] == "ADMIN"

    # Confirm rotated tokens were persisted
    saved = local_mcp.load_cloud_config()
    assert saved["oauth_access_token"] == "fresh-token"
    assert saved["oauth_refresh_token"] == "rt-new"
    assert len(calls) == 3  # 401 -> /oauth/token -> retry 200


# ---------------------------------------------------------------------------
# Sprint 2: 1yr/3yr CUD Pricing, Live TPU Cloud Quotas, Multi-Project Hunt
# ---------------------------------------------------------------------------


def test_pricing_includes_1yr_and_3yr_cud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")
    spec = GPU_CATALOG["nvidia-h100-80gb"]
    shape = resolve_machine_shape(spec, 8)
    est = pricing.estimate_hourly_cost(spec, shape, region="europe-west4", consumption_model="ON_DEMAND", live_lookup=False)
    assert est["cud_1yr_hourly_usd"] < est["total_hourly_usd"]
    assert est["cud_3yr_hourly_usd"] < est["cud_1yr_hourly_usd"]
    assert est["cud_1yr_hourly_usd"] == round(est["total_hourly_usd"] * 0.63, 2)
    assert est["cud_3yr_hourly_usd"] == round(est["total_hourly_usd"] * 0.45, 2)

    rec = local_mcp.recommend_gpu_architecture(workload_type="inference", model_params_b=70, geo_constraint="EU")
    assert rec["recommendations"]
    first = rec["recommendations"][0]
    assert first["est_cud_1yr_hourly_usd"] < first["est_ondemand_hourly_usd"]
    assert first["est_cud_3yr_hourly_usd"] < first["est_cud_1yr_hourly_usd"]


def test_live_tpu_cloud_quotas_parser_and_multi_project_hunt(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Test live Cloud Quotas REST parser for TPU v6e chip quotas
    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "quotaInfos": [
                    {
                        "quotaId": "TpuV6eChipsPerProjectPerZone",
                        "metric": "tpu.googleapis.com/v6e_chips",
                        "dimensionsInfos": [
                            {"dimensions": {"zone": "europe-west4-a"}, "details": {"value": "64"}},
                            {"dimensions": {"zone": "us-east1-d"}, "details": {"value": "0"}},
                        ],
                    },
                    {
                        "quotaId": "PreemptibleTpuV6eChipsPerProjectPerZone",
                        "metric": "tpu.googleapis.com/preemptible_v6e_chips",
                        "dimensionsInfos": [
                            {"dimensions": {"zone": "europe-west4-a"}, "details": {"value": "128"}},
                        ],
                    },
                ]
            }

    class _FakeCreds:
        valid = True
        token = "fake-token"

    monkeypatch.setattr(gcp_collector.google.auth, "default", lambda scopes=None: (_FakeCreds(), "proj-a"))
    monkeypatch.setattr(gcp_collector.httpx, "get", lambda *a, **kw: _FakeResp())

    quotas = gcp_collector._fetch_tpu_live_quotas("proj-a")
    assert quotas["europe-west4-a"]["TPU_V6E_CHIPS"] == 64.0
    assert quotas["europe-west4-a"]["PREEMPTIBLE_TPU_V6E_CHIPS"] == 128.0
    assert quotas["us-east1-d"]["TPU_V6E_CHIPS"] == 0.0

    # 2. Test parallel multi-project hunt merging & ranking
    def fake_single_hunt(project_id: str, **kwargs: Any) -> dict[str, Any]:
        score = 88 if project_id == "proj-b" else 35
        path = "RESERVATION" if project_id == "proj-b" else "QUOTA_INCREASE_NEEDED"
        approval = "Self-Service (Shared Reservation)" if project_id == "proj-b" else "Google Approval (Quota Uplift)"
        opt = {
            "project_id": project_id,
            "score": score,
            "region": "europe-west4",
            "zone": "europe-west4-a",
            "gpu_type": "nvidia-h100-80gb",
            "gpu_display": "NVIDIA H100 80GB",
            "vm_count": 1,
            "machine_type": "a3-highgpu-8g",
            "total_gpus": 8,
            "consumption_path": path,
            "approval_type": approval,
            "is_shared_reservation": project_id == "proj-b",
            "est_hourly_usd": 82.0,
        }
        return {
            "project_id": project_id,
            "top_options": [opt],
            "all_options": [opt],
            "spot_advisor_summary": {"regions_probed": 1, "zones_scored": 1},
        }

    monkeypatch.setattr(gcp_collector, "run_gpu_hunt", fake_single_hunt)
    merged = gcp_collector.run_multi_project_hunt(["proj-a", "proj-b"], gpu_type="nvidia-h100-80gb", gpu_count=8)
    assert merged["projects_probed"] == ["proj-a", "proj-b"]
    assert merged["top_options"][0]["project_id"] == "proj-b"
    assert merged["top_options"][0]["is_shared_reservation"] is True
    assert "proj-b" in merged["diagnosis"]


# ---------------------------------------------------------------------------
# Sprint 3: 4-Role RBAC, 4-Eyes Separation of Duties, Org Burn Cap, Profiles, Idle Detector
# ---------------------------------------------------------------------------


class _EnterpriseMemStore:
    def __init__(self) -> None:
        self.requests: dict[str, dict[str, Any]] = {}
        self.missions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self.user_settings: dict[str, dict[str, Any]] = {}
        self.zone_stats: dict[str, dict[str, Any]] = {}
        self.vertex_calls: list[tuple[str, str]] = []

    def create_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        rid = f"req-{len(self.requests) + 1}"
        doc = {
            "request_id": rid,
            "status": "AWAITING_APPROVAL",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        self.requests[rid] = dict(doc)
        return dict(doc)

    def get_request(self, request_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        doc = self.requests.get(request_id)
        if not doc:
            return None
        if owner_email and doc.get("owner_email", "").lower() != owner_email.lower():
            raise PermissionError(f"Request '{request_id}' belongs to a different user.")
        return dict(doc)

    def list_requests(self, owner_email: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        items = [
            dict(d)
            for d in self.requests.values()
            if not owner_email or d.get("owner_email", "").lower() == owner_email.lower()
        ]
        return items[:limit]

    def list_provisioning_requests(self, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(d) for d in self.requests.values() if d.get("status") == "PROVISIONING"][:limit]

    def list_active_missions(self, limit: int = 100) -> list[dict[str, Any]]:
        return []

    def claim_for_provisioning(
        self,
        request_id: str,
        owner_email: str,
        call_source: str = "web_ui",
        allow_peer_approval: bool = False,
    ) -> dict[str, Any]:
        doc = self.requests.get(request_id)
        assert doc is not None
        if doc.get("owner_email", "").lower() != owner_email.lower() and not allow_peer_approval:
            raise PermissionError("belongs to a different user")
        doc["status"] = "PROVISIONING"
        doc["approved_by"] = owner_email.lower()
        return dict(doc)

    def update_request_status(
        self,
        request_id: str,
        status: str,
        extra: dict[str, Any] | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        self.requests[request_id]["status"] = status
        if extra:
            self.requests[request_id].update(extra)
        return dict(self.requests[request_id])

    def get_user_notification_settings(self, owner_email: str) -> dict[str, Any]:
        return dict(
            self.user_settings.get(
                owner_email.lower(),
                {
                    "owner_email": owner_email.lower(),
                    "google_chat_webhook_url": "",
                    "slack_webhook_url": "",
                    "teams_webhook_url": "",
                    "custom_webhook_url": "",
                    "custom_webhook_secret": "",
                },
            )
        )

    def save_user_notification_settings(self, owner_email: str, **kwargs: Any) -> dict[str, Any]:
        cur = self.get_user_notification_settings(owner_email)
        for k, v in kwargs.items():
            if v is not None:
                cur[k] = v.strip()
        self.user_settings[owner_email.lower()] = cur
        return cur

    def save_notification_log(self, payload: dict[str, Any]) -> dict[str, Any]:
        doc = {"notification_id": f"n-{len(self.notifications) + 1}", **payload}
        self.notifications.append(doc)
        return doc

    def record_zone_capacity_observation(self, *, zone: str, gpu_type: str, matched: bool, score: int, utc_hour: int) -> None:
        key = f"{gpu_type}__{zone}"
        cur = self.zone_stats.setdefault(key, {"zone": zone, "gpu_type": gpu_type, "total_checks": 0, "total_hits": 0, "hourly": {}})
        cur["total_checks"] += 1
        cur["total_hits"] += 1 if matched else 0
        h = f"{utc_hour:02d}"
        b = cur["hourly"].setdefault(h, {"checks": 0, "hits": 0})
        b["checks"] += 1
        b["hits"] += 1 if matched else 0

    def get_zone_capacity_history(self, gpu_type: str, limit: int = 8) -> list[dict[str, Any]]:
        out = []
        for d in self.zone_stats.values():
            if d["gpu_type"] != gpu_type:
                continue
            out.append(
                {
                    "zone": d["zone"],
                    "gpu_type": gpu_type,
                    "total_checks": d["total_checks"],
                    "hit_rate_pct": round((d["total_hits"] / max(1, d["total_checks"])) * 100.0, 1),
                    "best_utc_hour": "03:00Z",
                }
            )
        return out[:limit]

    def record_vertex_ai_usage(self, model: str, trigger_reason: str) -> None:
        self.vertex_calls.append((model, trigger_reason))

    def get_vertex_ai_usage_summary(self) -> dict[str, Any]:
        return {
            "month": "2026-12",
            "escalations_count": len(self.vertex_calls),
            "est_monthly_cost_usd": round(len(self.vertex_calls) * 0.0012, 4),
        }


def test_rbac_four_eyes_and_org_hourly_burn_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _EnterpriseMemStore()
    monkeypatch.setattr(mcp_server, "get_firestore_store", lambda: store)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "ent-proj")
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")
    monkeypatch.setenv("REQUIRE_PEER_APPROVAL_ABOVE_USD", "10.0")
    monkeypatch.setenv("ORG_MAX_HOURLY_USD", "120.0")

    roles_map = {
        "viewer@co.com": "VIEWER",
        "req@co.com": "REQUESTER",
        "alice@co.com": "APPROVER",
        "bob@co.com": "APPROVER",
        "admin@co.com": "ADMIN",
    }
    monkeypatch.setattr(
        oauth_provider,
        "_get_allowed_users_overrides",
        lambda: {"added_emails": [], "revoked_emails": [], "user_passcodes": {}, "user_roles": roles_map},
    )
    monkeypatch.setattr(
        mcp_server,
        "execute_gcp_provisioning",
        lambda req: {"ok": True, "status": "PROVISIONED", "operation_name": "op-1", "gcp_resource_name": req["gcp_resource_name"]},
    )
    monkeypatch.setattr(
        provisioner,
        "run_gpu_hunt",
        lambda **kw: {"top_options": [{"zone": "europe-west4-a", "quota_od_free": 16, "quota_spot_free": 16}]},
    )
    monkeypatch.setattr(
        provisioner,
        "resolve_network_interface",
        lambda project_id, region: {"network": "global/networks/default"},
    )

    # 1. VIEWER cannot create a proposal
    t_auth = CURRENT_AUTH_EMAIL.set("viewer@co.com")
    try:
        with pytest.raises(PermissionError, match="VIEWER"):
            mcp_server.propose_gpu_provisioning(zone="europe-west4-a", gpu_type="nvidia-l4", gpu_count=1)
    finally:
        CURRENT_AUTH_EMAIL.reset(t_auth)

    # 2. REQUESTER can create a proposal, but CANNOT approve it
    t_auth = CURRENT_AUTH_EMAIL.set("req@co.com")
    t_src = CURRENT_CALL_SOURCE.set("web_ui")
    try:
        prop_small = mcp_server.propose_gpu_provisioning(zone="europe-west4-a", gpu_type="nvidia-l4", gpu_count=1)
        res_denied = mcp_server.approve_gpu_request(request_id=prop_small["request_id"])
        assert res_denied["approved"] is False
        assert "RBAC denied" in res_denied["error"]
    finally:
        CURRENT_CALL_SOURCE.reset(t_src)
        CURRENT_AUTH_EMAIL.reset(t_auth)

    # 3. 4-Eyes Separation of Duties: Alice proposes expensive 8x H100 (~$88/hr > $10/hr threshold)
    t_auth = CURRENT_AUTH_EMAIL.set("alice@co.com")
    t_src = CURRENT_CALL_SOURCE.set("web_ui")
    try:
        prop_big = mcp_server.propose_gpu_provisioning(
            zone="europe-west4-a", gpu_type="nvidia-h100-80gb", gpu_count=8, provisioning_model="ON_DEMAND"
        )
        # Alice cannot self-approve
        self_res = mcp_server.approve_gpu_request(request_id=prop_big["request_id"])
        assert self_res["approved"] is False
        assert "4-Eyes Separation of Duties" in self_res["error"]
    finally:
        CURRENT_CALL_SOURCE.reset(t_src)
        CURRENT_AUTH_EMAIL.reset(t_auth)

    # 4. Bob (peer APPROVER) CAN peer-approve Alice's expensive proposal!
    t_auth = CURRENT_AUTH_EMAIL.set("bob@co.com")
    t_src = CURRENT_CALL_SOURCE.set("web_ui")
    try:
        peer_res = mcp_server.approve_gpu_request(request_id=prop_big["request_id"])
        assert peer_res["approved"] is True
        assert peer_res["status"] == "PROVISIONED"
    finally:
        CURRENT_CALL_SOURCE.reset(t_src)
        CURRENT_AUTH_EMAIL.reset(t_auth)

    # 5. Org-Wide Burn Cap: active burn is already ~$88/hr; approving another ~$88/hr exceeds $120/hr cap!
    t_auth = CURRENT_AUTH_EMAIL.set("alice@co.com")
    t_src = CURRENT_CALL_SOURCE.set("web_ui")
    try:
        prop_over = mcp_server.propose_gpu_provisioning(
            zone="europe-west4-a", gpu_type="nvidia-h100-80gb", gpu_count=8, provisioning_model="ON_DEMAND"
        )
    finally:
        CURRENT_CALL_SOURCE.reset(t_src)
        CURRENT_AUTH_EMAIL.reset(t_auth)

    t_auth = CURRENT_AUTH_EMAIL.set("bob@co.com")
    t_src = CURRENT_CALL_SOURCE.set("web_ui")
    try:
        cap_res = mcp_server.approve_gpu_request(request_id=prop_over["request_id"])
        assert cap_res["approved"] is False
        assert "ORG_MAX_HOURLY_USD" in cap_res["error"]
    finally:
        CURRENT_CALL_SOURCE.reset(t_src)
        CURRENT_AUTH_EMAIL.reset(t_auth)

    # 6. Governance status tool reports accurate burn, headroom, and 4-eyes status
    t_auth = CURRENT_AUTH_EMAIL.set("admin@co.com")
    try:
        gov = mcp_server.get_enterprise_governance_status()
        assert gov["role"] == "ADMIN"
        assert gov["org_finops"]["active_resource_count"] == 1
        assert gov["org_finops"]["four_eyes_enabled"] is True
        assert gov["org_finops"]["org_max_hourly_usd"] == 120.0
    finally:
        CURRENT_AUTH_EMAIL.reset(t_auth)


def test_enterprise_provisioning_profiles_gke_future_res_and_idle_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")
    monkeypatch.setenv("SHARED_VPC_SUBNET", "projects/host-proj/regions/europe-west4/subnetworks/ml-subnet")
    monkeypatch.setenv("DISABLE_EXTERNAL_IP", "true")
    monkeypatch.setenv("VM_KMS_KEY_NAME", "projects/p/locations/europe-west4/keyRings/k/cryptoKeys/c")
    monkeypatch.setenv("VM_SERVICE_ACCOUNT", "ml-runner@p.iam.gserviceaccount.com")
    monkeypatch.setenv("FINOPS_REQUIRED_LABELS", "cost-center=ml-research,env=prod")

    # 1. VM payload honors Shared VPC, No External IP, CMEK, Workload SA, and FinOps labels
    vm = provisioner.build_instance_payload(
        project_id="ent-proj",
        zone="europe-west4-a",
        gpu_type="nvidia-l4",
        gpu_count=1,
        provisioning_model="DWS_FLEX_START",
    )
    ni = vm["network_interfaces"][0]
    assert ni["subnetwork"].endswith("/subnetworks/ml-subnet")
    assert "access_configs" not in ni  # No public IP!
    assert vm["disks"][0]["disk_encryption_key"]["kms_key_name"].endswith("/cryptoKeys/c")
    assert vm["service_accounts"][0]["email"] == "ml-runner@p.iam.gserviceaccount.com"
    assert vm["labels"]["cost-center"] == "ml-research"
    assert vm["labels"]["env"] == "prod"

    # 2. GKE Node Pool & Future Reservation proposals
    monkeypatch.setattr(
        provisioner,
        "run_gpu_hunt",
        lambda **kw: {"top_options": [{"zone": "europe-west4-a", "quota_od_free": 16, "quota_spot_free": 16}]},
    )
    monkeypatch.setattr(
        provisioner,
        "resolve_network_interface",
        lambda project_id, region: {"network": "global/networks/default"},
    )
    gke_prop = provisioner.build_provisioning_proposal(
        project_id="ent-proj",
        zone="europe-west4-a",
        gpu_type="tpu-v6e-trillium",
        gpu_count=8,
        provisioning_model="DWS_FLEX_START",
        resource_kind="GKE_NODE_POOL",
        owner_email="alice@co.com",
        cluster_name="prod-gke-ai",
    )
    assert gke_prop["resource_kind"] == "GKE_NODE_POOL"
    assert gke_prop["gcp_payload"]["cluster_name"] == "prod-gke-ai"
    assert gke_prop["gcp_payload"]["nodePool"]["placementPolicy"]["tpuTopology"] == "2x4"

    fr_prop = provisioner.build_provisioning_proposal(
        project_id="ent-proj",
        zone="europe-west4-a",
        gpu_type="nvidia-h100-80gb",
        gpu_count=8,
        provisioning_model="ON_DEMAND",
        resource_kind="FUTURE_RESERVATION",
        owner_email="alice@co.com",
    )
    assert fr_prop["resource_kind"] == "FUTURE_RESERVATION"
    assert fr_prop["gcp_payload"]["planningStatus"] == "SUBMITTED"

    # 3. Idle Accelerator Detector fires IDLE_ACCELERATOR alert during worker tick
    store = _EnterpriseMemStore()
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    store.requests["req-idle"] = {
        "request_id": "req-idle",
        "owner_email": "alice@co.com",
        "project_id": "ent-proj",
        "zone": "europe-west4-a",
        "resource_kind": "VM_INSTANCE",
        "gcp_resource_name": "gpu-hunter-h100-abc123",
        "gpu_type": "nvidia-h100-80gb",
        "gpu_count": 8,
        "est_hourly_usd": 88.0,
        "status": "PROVISIONED",
        "created_at": old_ts,
        "updated_at": old_ts,
    }
    monkeypatch.setattr(governance, "_query_instance_avg_utilization", lambda proj, name, lookback_minutes=120: 0.012)

    tick = background_worker.run_worker_tick(store)
    assert tick["idle_alerts_sent"] == 1
    assert any(n["event_type"] == "IDLE_ACCELERATOR" for n in store.notifications)
    assert store.requests["req-idle"].get("last_idle_alert_at")


# ---------------------------------------------------------------------------
# Sprint 4: Microsoft Teams Adaptive Card, HMAC-SHA256 Custom Webhook & Historical Memory
# ---------------------------------------------------------------------------


def test_teams_adaptive_card_hmac_webhook_and_historical_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Teams URL auto-detection & Adaptive Card payload
    teams_url = "https://contoso.webhook.office.com/webhookb2/abc/IncomingWebhook/123"
    chan, clean = notifier.detect_and_validate_chat_webhook_url(teams_url)
    assert chan == "teams"
    assert clean == teams_url

    card = notifier.build_teams_adaptive_card(
        event_type="PROPOSAL_CREATED",
        headline="8x TPU v6e Trillium ready",
        summary="Found capacity in europe-west4-a",
        facts=[("Zone", "europe-west4-a"), ("Cost", "$14.73/hr")],
        next_steps=["Approve in Dashboard"],
    )
    assert card["attachments"][0]["content"]["type"] == "AdaptiveCard"
    assert card["attachments"][0]["content"]["version"] == "1.4"

    # 2. HMAC-SHA256 Signed Custom Webhook verification
    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, timeout: float = 15.0) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def post(self, url: str, headers: dict[str, str], content: bytes) -> Any:
            captured["url"] = url
            captured["headers"] = headers
            captured["content"] = content

            class _R:
                status_code = 200
                text = "ok"

            return _R()

    monkeypatch.setattr(notifier.httpx, "Client", _FakeClient)
    secret = "whsec_enterprise_test_key"
    res = notifier.deliver_signed_custom_webhook(
        webhook_url="https://hooks.internal.company.com/capacity",
        hmac_secret=secret,
        event_type="PROPOSAL_CREATED",
        headline="H100 Found",
        summary="Ready in europe-west4-a",
        facts=[("Zone", "europe-west4-a")],
        next_steps=["Approve"],
        mission_id="m-1",
    )
    assert res["ok"] is True
    expected_sig = "sha256=" + hmac.new(secret.encode("utf-8"), captured["content"], hashlib.sha256).hexdigest()
    assert captured["headers"]["X-Capacity-Hunter-Signature"] == expected_sig

    # 3. Historical Capacity Memory passed to Vertex AI Gemini escalation prompt
    captured_prompt: dict[str, Any] = {}

    def fake_vertex_call(project_id: str, location: str, model: str, prompt_payload: dict[str, Any], **kw: Any) -> tuple[dict[str, Any], str, str]:
        captured_prompt.update(prompt_payload)
        return (
            {
                "root_cause": "REGIONAL_STOCKOUT",
                "headline": "Retry at 03:00Z or pivot to TPU v6e",
                "diagnosis": "Historical memory shows 82% hit rate at 03:00Z in europe-west4-a.",
                "recommended_pivots": [
                    {
                        "title": "Pivot to 8x TPU v6e",
                        "gpu_type": "tpu-v6e-trillium",
                        "gpu_count": 8,
                        "zone": "europe-west4-a",
                        "consumption_model": "DWS_FLEX_START",
                        "est_hourly_usd": 14.73,
                        "why": "Available now",
                    }
                ],
                "next_steps": ["Pivot to TPU v6e"],
            },
            "gemini-3-flash-preview",
            "global",
        )

    monkeypatch.setenv("ENABLE_VERTEX_AI_ESCALATION", "true")
    monkeypatch.setattr(vertex_advisor, "_call_vertex_gemini_json", fake_vertex_call)

    advice = vertex_advisor.generate_escalation_advice(
        mission={"mission_id": "m-1", "project_id": "ent-proj", "gpu_type": "nvidia-h100-80gb", "gpu_count": 8},
        all_options=[],
        trigger_reason="prolonged_no_match",
        historical_stats=[{"zone": "europe-west4-a", "hit_rate_pct": 82.0, "best_utc_hour": "03:00Z"}],
    )
    assert advice["advisor_source"] == "vertex_ai:gemini-3-flash-preview"
    assert captured_prompt["historical_zone_memory"][0]["best_utc_hour"] == "03:00Z"


def test_web_api_governance_and_role_routes_exist() -> None:
    routes = {getattr(r, "path", "") for r in web_app.app.routes}
    assert "/api/governance/status" in routes
    assert "/api/admin/allowed-users/role" in routes
    assert "get_enterprise_governance_status" in {t["name"] for t in local_mcp.TOOL_REGISTRY}


def test_external_antigravity_vsix_extension_manifest_and_assets() -> None:
    ext_dir = REPO_ROOT / "antigravity-extension"
    pkg_path = ext_dir / "package.json"
    assert pkg_path.is_file()
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    assert pkg["name"] == "capacity-hunter-antigravity"
    assert pkg["main"] == "./src/extension.js"
    assert pkg["contributes"]["viewsContainers"]["activitybar"][0]["id"] == "capacityHunter"
    assert pkg["contributes"]["views"]["capacityHunter"][0]["type"] == "webview"
    assert (ext_dir / "media" / "sidebar-icon.svg").is_file()
    assert (ext_dir / "media" / "icon.png").is_file()
    for rel in ("src/extension.js", "src/apiClient.js", "src/mcpInstaller.js", "src/webviewHtml.js", "test/extension.test.js"):
        assert (ext_dir / rel).is_file()
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci-and-release.yml").read_text(encoding="utf-8")
    assert "package-antigravity-vsix" in ci_text
    assert "@vscode/vsce package" in ci_text
