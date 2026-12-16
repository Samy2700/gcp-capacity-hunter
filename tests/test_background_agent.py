from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi.testclient import TestClient
import pytest

from gpu_hunter_mcp import background_worker, mcp_server, notifier, web_app
from gpu_hunter_mcp.auth_context import CURRENT_AUTH_EMAIL, CURRENT_CALL_SOURCE
from gpu_hunter_mcp.firestore_store import summarize_missions


class _InMemoryV2Store:
    """In-memory stand-in for FirestoreStore covering requests, missions, events, and notification logs."""

    def __init__(self) -> None:
        self.requests: dict[str, dict[str, Any]] = {}
        self.missions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self.user_settings: dict[str, dict[str, Any]] = {}

    def create_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        rid = f"req-{len(self.requests) + 1}"
        doc = {
            "request_id": rid,
            "status": "AWAITING_APPROVAL",
            "created_at": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        self.requests[rid] = dict(doc)
        return dict(doc)

    def get_request(self, request_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        doc = self.requests.get(request_id)
        if not doc:
            return None
        if owner_email and doc.get("owner_email", "").lower() != owner_email.lower():
            raise PermissionError("belongs to a different user")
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
        self.requests[request_id]["status"] = "PROVISIONING"
        self.requests[request_id]["approval_source"] = call_source
        return dict(self.requests[request_id])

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

    def create_mission(self, payload: dict[str, Any]) -> dict[str, Any]:
        mid = payload.get("mission_id") or f"mission-{len(self.missions) + 1}"
        now_dt = datetime.now(timezone.utc)
        duration_days = int(payload.get("duration_days") or 7)
        doc = {
            "mission_id": mid,
            "status": "ACTIVE",
            "action_mode": "NOTIFY_AND_PROPOSE",
            "duration_days": duration_days,
            "poll_interval_seconds": int(payload.get("poll_interval_seconds") or 300),
            "created_at": now_dt.isoformat(),
            "updated_at": now_dt.isoformat(),
            "expires_at": payload.get("expires_at") or (now_dt + timedelta(days=duration_days)).isoformat(),
            "next_check_at": payload.get("next_check_at") or now_dt.isoformat(),
            "attempt_count": 0,
            "last_checked_at": None,
            "last_summary": "Scheduled",
            "best_candidate": None,
            "cooldown_zones": {},
            "lease_until": None,
            "lease_owner": None,
            "linked_request_id": None,
            "notify_email": payload.get("notify_email") or payload.get("owner_email", ""),
            "notify_cooldown_minutes": 60,
            "last_notified_at": None,
            "unread_alert": False,
            "unread_alert_summary": "",
            **payload,
        }
        doc["mission_id"] = mid
        self.missions[mid] = dict(doc)
        self.add_mission_event(mission_id=mid, owner_email=doc["owner_email"], event_type="CREATED", summary="Created")
        return dict(doc)

    def get_mission(self, mission_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        doc = self.missions.get(mission_id)
        if not doc:
            return None
        if owner_email and doc.get("owner_email", "").lower() != owner_email.lower():
            raise PermissionError("belongs to a different user")
        return dict(doc)

    def list_missions(
        self,
        owner_email: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        items = [dict(d) for d in self.missions.values()]
        if owner_email:
            items = [m for m in items if m.get("owner_email", "").lower() == owner_email.lower()]
        if status:
            items = [m for m in items if m.get("status", "").upper() == status.upper()]
        return items[:limit]

    def list_active_missions(self, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(d) for d in self.missions.values() if d.get("status") == "ACTIVE"][:limit]

    def find_mission_by_linked_request(self, request_id: str) -> dict[str, Any] | None:
        for d in self.missions.values():
            if d.get("linked_request_id") == request_id:
                return dict(d)
        return None

    def claim_mission_for_tick(
        self,
        mission_id: str,
        lease_owner: str,
        lease_seconds: int = 180,
        force: bool = False,
    ) -> dict[str, Any] | None:
        doc = self.missions.get(mission_id)
        if not doc or doc.get("status") != "ACTIVE":
            return None
        now_dt = datetime.now(timezone.utc)
        if doc.get("lease_until"):
            lease_dt = datetime.fromisoformat(doc["lease_until"])
            if lease_dt > now_dt:
                return None
        if not force and doc.get("next_check_at"):
            next_dt = datetime.fromisoformat(doc["next_check_at"])
            if next_dt > now_dt:
                return None
        doc["lease_until"] = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        doc["lease_owner"] = lease_owner
        return dict(doc)

    def update_mission(self, mission_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        self.missions[mission_id].update(updates)
        self.missions[mission_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
        return dict(self.missions[mission_id])

    def delete_mission(self, mission_id: str, owner_email: str | None = None) -> bool:
        self.get_mission(mission_id, owner_email=owner_email)
        return self.missions.pop(mission_id, None) is not None

    def add_mission_event(
        self,
        *,
        mission_id: str,
        owner_email: str,
        event_type: str,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ev = {
            "event_id": f"ev-{len(self.events) + 1}",
            "mission_id": mission_id,
            "owner_email": owner_email,
            "event_type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "summary": summary,
            "details": details or {},
        }
        self.events.append(ev)
        return dict(ev)

    def list_mission_events(
        self,
        mission_id: str,
        owner_email: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if owner_email:
            self.get_mission(mission_id, owner_email=owner_email)
        return [dict(e) for e in reversed(self.events) if e["mission_id"] == mission_id][:limit]

    def save_notification_log(self, payload: dict[str, Any]) -> dict[str, Any]:
        doc = {
            "notification_id": f"notif-{len(self.notifications) + 1}",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "read": False,
            **payload,
        }
        self.notifications.append(doc)
        return dict(doc)

    def list_notification_logs(
        self,
        owner_email: str | None = None,
        mission_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        items = list(reversed(self.notifications))
        if owner_email:
            items = [n for n in items if n.get("owner_email", "").lower() == owner_email.lower()]
        if mission_id:
            items = [n for n in items if n.get("mission_id") == mission_id]
        return [dict(n) for n in items[:limit]]

    def mark_notifications_read(self, owner_email: str, mission_id: str | None = None) -> int:
        count = 0
        for n in self.notifications:
            if n.get("owner_email", "").lower() == owner_email.lower():
                if mission_id and n.get("mission_id") != mission_id:
                    continue
                if not n.get("read"):
                    n["read"] = True
                    count += 1
        for m in self.missions.values():
            if m.get("owner_email", "").lower() == owner_email.lower():
                if not mission_id or m["mission_id"] == mission_id:
                    m["unread_alert"] = False
        return count

    def get_user_notification_settings(self, owner_email: str) -> dict[str, Any]:
        key = owner_email.strip().lower()
        return dict(
            self.user_settings.get(key)
            or {"owner_email": key, "google_chat_webhook_url": "", "slack_webhook_url": ""}
        )

    def save_user_notification_settings(
        self,
        owner_email: str,
        *,
        google_chat_webhook_url: str | None = None,
        slack_webhook_url: str | None = None,
    ) -> dict[str, Any]:
        key = owner_email.strip().lower()
        cur = self.get_user_notification_settings(key)
        if google_chat_webhook_url is not None:
            cur["google_chat_webhook_url"] = google_chat_webhook_url.strip()
        if slack_webhook_url is not None:
            cur["slack_webhook_url"] = slack_webhook_url.strip()
        self.user_settings[key] = dict(cur)
        return dict(cur)


def _sample_option(
    zone: str = "europe-west4-a",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    path: str = "SPOT",
    approval: str = "Self-Service (Spot / DWS Quota)",
    score: int = 84,
    est_hourly: float = 28.0,
    obtainability: float | None = 0.78,
) -> dict[str, Any]:
    return {
        "score": score,
        "region": zone.rsplit("-", 1)[0],
        "zone": zone,
        "gpu_type": gpu_type,
        "gpu_display": "NVIDIA H100 (80GB)",
        "is_fallback": False,
        "machine_type": "a3-highgpu-8g",
        "gpus_per_vm": 8,
        "vm_count": 1,
        "total_gpus": gpu_count,
        "consumption_path": path,
        "approval_type": approval,
        "quota_od_free": 0.0 if path == "SPOT" else float(gpu_count),
        "quota_spot_free": float(gpu_count) if path == "SPOT" else 0.0,
        "recent_stockouts_48h": 0,
        "spot_obtainability": obtainability,
        "supports_calendar_mode": True,
        "est_hourly_usd": est_hourly,
    }


def _fake_proposal(**kwargs: Any) -> dict[str, Any]:
    return {
        "owner_email": kwargs["owner_email"],
        "status": "AWAITING_APPROVAL",
        "project_id": kwargs["project_id"],
        "region": kwargs["zone"].rsplit("-", 1)[0],
        "zone": kwargs["zone"],
        "gpu_type": kwargs["gpu_type"],
        "gpu_count": kwargs["gpu_count"],
        "vm_count": 1,
        "machine_type": "a3-highgpu-8g",
        "provisioning_model": kwargs["provisioning_model"],
        "resource_kind": kwargs["resource_kind"],
        "gcp_resource_name": f"gpu-hunter-h100-{kwargs['zone'][-1]}",
        "est_hourly_usd": 28.0,
        "gcp_payload": {"name": f"gpu-hunter-h100-{kwargs['zone'][-1]}"},
    }


def test_notify_and_propose_miss_then_hit_creates_proposal_and_email(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _InMemoryV2Store()
    monkeypatch.setattr(mcp_server, "get_firestore_store", lambda: store)
    monkeypatch.setattr(background_worker, "build_provisioning_proposal", _fake_proposal)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SENDGRID_API_KEY", raising=False)

    # First check: only quota-blocked option -> no match
    hunt_responses = [
        {
            "all_options": [
                _sample_option(
                    path="QUOTA_INCREASE_NEEDED",
                    approval="Google Approval Required",
                    score=35,
                    obtainability=0.1,
                )
            ]
        },
        # Second check: Spot capacity appears!
        {"all_options": [_sample_option(zone="europe-west4-a", score=86, est_hourly=28.0, obtainability=0.82)]},
    ]
    call_idx = {"i": 0}

    def fake_hunt(**_: Any) -> dict[str, Any]:
        idx = min(call_idx["i"], len(hunt_responses) - 1)
        call_idx["i"] += 1
        return hunt_responses[idx]

    monkeypatch.setattr(background_worker, "run_gpu_hunt", fake_hunt)

    email_tok = CURRENT_AUTH_EMAIL.set("alice@company.com")
    src_tok = CURRENT_CALL_SOURCE.set("mcp_client")
    try:
        started = mcp_server.start_background_hunt(
            project_id="demo-proj",
            gpu_type="nvidia-h100-80gb",
            gpu_count=8,
            consumption_model="SPOT",
            geo_constraint="EU",
            duration_days=7,
            check_calendar_mode=False,
        )
    finally:
        CURRENT_CALL_SOURCE.reset(src_tok)
        CURRENT_AUTH_EMAIL.reset(email_tok)

    assert started["started"] is True
    mission = started["mission"]
    assert mission["status"] == "ACTIVE"
    assert mission["attempt_count"] == 1
    assert mission["linked_request_id"] is None

    # Second tick finds capacity -> creates $0 proposal + logs email alert
    tick2 = background_worker.run_worker_tick(store, force=True)
    assert tick2["processed_count"] == 1
    assert tick2["processed"][0]["outcome"] == "PROPOSAL_CREATED"

    updated = store.get_mission(mission["mission_id"])
    assert updated is not None
    assert updated["status"] == "MATCH_FOUND"
    assert updated["attempt_count"] == 2
    assert updated["unread_alert"] is True
    assert updated["linked_request_id"] == "req-1"

    req = store.get_request("req-1")
    assert req is not None
    assert req["status"] == "AWAITING_APPROVAL"
    assert req["zone"] == "europe-west4-a"

    assert len(store.notifications) == 1
    assert store.notifications[0]["to_email"] == "alice@company.com"
    assert store.notifications[0]["status"] == "LOGGED_ONLY"
    assert "europe-west4-a" in store.notifications[0]["subject"]


def test_auto_provision_requires_confirmation_and_fails_over_on_stockout(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _InMemoryV2Store()
    monkeypatch.setenv("ENABLE_LIVE_PROVISIONING", "true")
    monkeypatch.setattr(mcp_server, "get_firestore_store", lambda: store)
    monkeypatch.setattr(background_worker, "build_provisioning_proposal", _fake_proposal)
    monkeypatch.setattr(
        background_worker,
        "run_gpu_hunt",
        lambda **_: {
            "all_options": [
                _sample_option(zone="europe-west4-a", score=90, est_hourly=28.0, obtainability=0.85),
                _sample_option(zone="europe-west4-b", score=85, est_hourly=28.0, obtainability=0.75),
            ]
        },
    )

    # Zone a hits stockout, zone b succeeds!
    def fake_exec(doc: dict[str, Any]) -> dict[str, Any]:
        if doc["zone"] == "europe-west4-a":
            return {"ok": False, "status": "FAILED", "error": "ZONE_RESOURCE_POOL_EXHAUSTED in europe-west4-a"}
        return {
            "ok": True,
            "status": "PROVISIONED",
            "operation_name": "op-999",
            "gcp_resource_name": doc["gcp_resource_name"],
        }

    monkeypatch.setattr(background_worker, "execute_gcp_provisioning", fake_exec)

    email_tok = CURRENT_AUTH_EMAIL.set("bob@company.com")
    src_tok = CURRENT_CALL_SOURCE.set("mcp_client")
    try:
        # Without explicit confirmation in chat, must return confirmation_required
        gate = mcp_server.start_background_hunt(
            project_id="demo-proj",
            gpu_type="nvidia-h100-80gb",
            gpu_count=8,
            action_mode="AUTO_PROVISION",
            max_hourly_usd=35.0,
            confirm_auto_provision=False,
        )
        assert gate["started"] is False
        assert gate["confirmation_required"] is True

        # With explicit confirmation, executes immediately and fails over a -> b
        started = mcp_server.start_background_hunt(
            project_id="demo-proj",
            gpu_type="nvidia-h100-80gb",
            gpu_count=8,
            action_mode="AUTO_PROVISION",
            max_hourly_usd=35.0,
            confirm_auto_provision=True,
            check_calendar_mode=False,
        )
    finally:
        CURRENT_CALL_SOURCE.reset(src_tok)
        CURRENT_AUTH_EMAIL.reset(email_tok)

    assert started["started"] is True
    mission = started["mission"]
    assert mission["status"] == "COMPLETED"
    assert "europe-west4-a" in mission["cooldown_zones"]
    assert mission["best_candidate"]["zone"] == "europe-west4-b"

    events = store.list_mission_events(mission["mission_id"])
    event_types = [e["event_type"] for e in events]
    assert "ZONE_FAILOVER" in event_types
    assert "PROVISIONED" in event_types
    assert len(store.notifications) == 1
    assert "Secured" in store.notifications[0]["subject"]


def test_mission_expiry_and_provisioning_auto_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _InMemoryV2Store()
    expired_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    m = store.create_mission({
        "owner_email": "alice@company.com",
        "project_id": "demo-proj",
        "gpu_type": "nvidia-h100-80gb",
        "gpu_count": 8,
        "expires_at": expired_iso,
    })

    # Also test auto-syncing an in-flight PROVISIONING request
    req = store.create_request({
        "owner_email": "alice@company.com",
        "project_id": "demo-proj",
        "zone": "europe-west4-a",
        "gpu_type": "nvidia-l4",
        "gpu_count": 1,
        "vm_count": 1,
        "machine_type": "g2-standard-4",
        "provisioning_model": "DWS_FLEX_START",
        "resource_kind": "VM_INSTANCE",
        "gcp_resource_name": "gpu-hunter-l4-123",
        "est_hourly_usd": 0.45,
        "status": "PROVISIONING",
    })
    store.requests[req["request_id"]]["status"] = "PROVISIONING"

    monkeypatch.setattr(
        background_worker,
        "sync_gcp_operation_status",
        lambda _doc: {"updated": True, "status": "PROVISIONED", "operation_note": "Operation DONE"},
    )

    tick = background_worker.run_worker_tick(store, force=True)
    assert tick["provisioning_sync"]["provisioned"] == 1
    assert store.get_request(req["request_id"])["status"] == "PROVISIONED"
    assert store.get_mission(m["mission_id"])["status"] == "EXPIRED"
    assert len(store.notifications) == 2


def test_smtp_and_resend_email_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_messages: list[Any] = []

    class _FakeSMTP:
        def __init__(self, host: str, port: int, timeout: int = 15) -> None:
            self.host = host
            self.port = port

        def __enter__(self) -> "_FakeSMTP":
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def ehlo(self) -> None:
            pass

        def starttls(self, context: Any = None) -> None:
            pass

        def login(self, user: str, password: str) -> None:
            assert user == "bot@company.com"
            assert password == "app-pass"

        def send_message(self, msg: Any) -> None:
            sent_messages.append(msg)

    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SENDGRID_API_KEY", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USERNAME", "bot@company.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-pass")
    monkeypatch.setattr(notifier.smtplib, "SMTP", _FakeSMTP)

    res = notifier.deliver_email(
        to_email="alice@company.com",
        subject="Test Subject",
        body_text="Hello world",
        body_html="<p>Hello world</p>",
    )
    assert res["ok"] is True
    assert res["status"] == "SENT"
    assert res["provider"] == "smtp"
    assert len(sent_messages) == 1
    assert sent_messages[0]["To"] == "alice@company.com"


def test_internal_worker_tick_requires_scheduler_oidc_token(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _InMemoryV2Store()
    monkeypatch.setattr(web_app, "get_firestore_store", lambda: store)
    monkeypatch.setenv("MCP_AUTH_MODE", "oauth")
    monkeypatch.setenv("TRUSTED_SCHEDULER_SA_EMAIL", "gpu-hunter-scheduler-sa@demo.iam.gserviceaccount.com")
    monkeypatch.setattr(
        web_app,
        "verify_trusted_scheduler_token",
        lambda tok: {"email": "gpu-hunter-scheduler-sa@demo.iam.gserviceaccount.com"} if tok == "valid-oidc" else None,
    )

    client = TestClient(web_app.app)
    r_unauth = client.post("/internal/worker/tick")
    assert r_unauth.status_code == 403

    r_bad = client.post("/internal/worker/tick", headers={"Authorization": "Bearer wrong"})
    assert r_bad.status_code == 403

    r_ok = client.post("/internal/worker/tick", headers={"Authorization": "Bearer valid-oidc"})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["active_missions_seen"] == 0
    assert body["processed_count"] == 0


def test_ui_includes_background_hunts_tab() -> None:
    client = TestClient(web_app.app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "3. Background Hunts" in resp.text
    assert "v2.0" in resp.text
    assert "startBackgroundMission" in resp.text
    assert "saveGoogleChatWebhook" in resp.text
    assert "enableBrowserNotifications" in resp.text
    assert "sendTestBrowserPopup" in resp.text
    assert summarize_missions([{"status": "ACTIVE", "attempt_count": 3, "unread_alert": True}])["active"] == 1


def test_google_chat_webhook_validation_and_card_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _InMemoryV2Store()
    monkeypatch.setattr(mcp_server, "get_firestore_store", lambda: store)

    # SSRF protection: reject non-Google-Chat hosts and http://
    with pytest.raises(ValueError):
        notifier.validate_google_chat_webhook_url("http://169.254.169.254/computeMetadata/v1/")
    with pytest.raises(ValueError):
        notifier.validate_google_chat_webhook_url("https://evil.example.com/v1/spaces/abc/messages")

    valid_url = "https://chat.googleapis.com/v1/spaces/AAAABBBB/messages?key=secret1&token=secret2"
    assert notifier.validate_google_chat_webhook_url(valid_url) == valid_url
    assert "secret1" not in notifier.mask_webhook_url(valid_url)
    assert "secret2" not in notifier.mask_webhook_url(valid_url)

    posted: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200
        text = '{"name":"spaces/AAAABBBB/messages/1"}'

    class _FakeHttpxClient:
        def __init__(self, timeout: float = 15.0) -> None:
            pass

        def __enter__(self) -> "_FakeHttpxClient":
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def post(self, url: str, headers: dict[str, str] | None = None, json: dict[str, Any] | None = None) -> _FakeResp:
            posted.append({"url": url, "json": json})
            return _FakeResp()

    monkeypatch.setattr(notifier.httpx, "Client", _FakeHttpxClient)

    email_tok = CURRENT_AUTH_EMAIL.set("samy@mgalite.altostrat.com")
    try:
        cfg_res = mcp_server.configure_google_chat_notifications(webhook_url=valid_url, send_test=True)
    finally:
        CURRENT_AUTH_EMAIL.reset(email_tok)

    assert cfg_res["configured"] is True
    assert cfg_res["test_delivery"]["status"] == "SENT"
    assert len(posted) == 1
    assert posted[0]["url"] == valid_url
    assert "cardsV2" in posted[0]["json"]
    assert posted[0]["json"]["cardsV2"][0]["card"]["header"]["title"] == "Capacity Hunter Bot"

    # Unified dispatcher should now deliver to Google Chat automatically
    notif = notifier.send_and_log_notification(
        store=store,
        owner_email="samy@mgalite.altostrat.com",
        to_email="samy@mgalite.altostrat.com",
        event_type="PROPOSAL_CREATED",
        headline="Capacity Found: 1x L4 in europe-west1-b",
        summary="Found 1x L4 ready for approval.",
        facts=[("Zone", "europe-west1-b"), ("Cost", "$0.81/hr")],
        next_steps=["Click Accept in Tab 1"],
    )
    assert notif["ok"] is True
    assert notif["provider"] == "google_chat"
    assert notif["status"] == "SENT"
    assert len(posted) == 2


def test_slack_webhook_validation_and_block_kit_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _InMemoryV2Store()
    monkeypatch.setattr(mcp_server, "get_firestore_store", lambda: store)

    # SSRF protection
    with pytest.raises(ValueError):
        notifier.validate_slack_webhook_url("http://127.0.0.1/services/T1/B1/abc")
    with pytest.raises(ValueError):
        notifier.detect_and_validate_chat_webhook_url("https://evil.example.com/services/T1/B1/abc")

    slack_url = "https://hooks.slack.com/services/T00000000/B00000000/SUPERSECRETTOKEN"
    kind, validated = notifier.detect_and_validate_chat_webhook_url(slack_url)
    assert kind == "slack"
    assert validated == slack_url
    assert "SUPERSECRETTOKEN" not in notifier.mask_webhook_url(slack_url)

    posted: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200
        text = "ok"

    class _FakeHttpxClient:
        def __init__(self, timeout: float = 15.0) -> None:
            pass

        def __enter__(self) -> "_FakeHttpxClient":
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def post(self, url: str, headers: dict[str, str] | None = None, json: dict[str, Any] | None = None) -> _FakeResp:
            posted.append({"url": url, "json": json})
            return _FakeResp()

    monkeypatch.setattr(notifier.httpx, "Client", _FakeHttpxClient)

    email_tok = CURRENT_AUTH_EMAIL.set("samy@mgalite.altostrat.com")
    try:
        res = mcp_server.configure_slack_notifications(webhook_url=slack_url, send_test=True)
    finally:
        CURRENT_AUTH_EMAIL.reset(email_tok)

    assert res["configured"] is True
    assert res["channel"] == "slack"
    assert res["test_delivery"]["status"] == "SENT"
    assert len(posted) == 1
    assert posted[0]["url"] == slack_url
    assert "blocks" in posted[0]["json"]
    assert posted[0]["json"]["blocks"][0]["type"] == "header"

    notif = notifier.send_and_log_notification(
        store=store,
        owner_email="samy@mgalite.altostrat.com",
        to_email="samy@mgalite.altostrat.com",
        event_type="PROPOSAL_CREATED",
        headline="Capacity Found: 1x L4 in europe-west1-b",
        summary="Ready for approval.",
        facts=[("Zone", "europe-west1-b"), ("Cost", "$0.81/hr")],
        next_steps=["Click Accept in Tab 1"],
    )
    assert notif["ok"] is True
    assert notif["provider"] == "slack"
    assert notif["status"] == "SENT"
    assert len(posted) == 2
