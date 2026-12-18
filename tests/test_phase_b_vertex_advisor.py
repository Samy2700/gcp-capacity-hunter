from datetime import datetime, timedelta, timezone
import json
from typing import Any

import pytest

from gpu_hunter_mcp import background_worker, vertex_advisor


class _FakeMissionStore:
    def __init__(self, mission: dict[str, Any]) -> None:
        self.missions: dict[str, dict[str, Any]] = {mission["mission_id"]: dict(mission)}
        self.events: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []

    def get_mission(self, mission_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        m = self.missions.get(mission_id)
        if not m:
            return None
        if owner_email and m["owner_email"] != owner_email:
            raise PermissionError("belongs to a different user")
        return dict(m)

    def update_mission(self, mission_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        self.missions[mission_id].update(fields)
        return dict(self.missions[mission_id])

    def add_mission_event(self, **kwargs: Any) -> str:
        self.events.append(dict(kwargs))
        return f"ev-{len(self.events)}"

    def log_notification(self, **kwargs: Any) -> dict[str, Any]:
        self.notifications.append(dict(kwargs))
        return {"notification_id": f"n-{len(self.notifications)}", **kwargs}

    def get_user_notification_settings(self, owner_email: str) -> dict[str, Any]:
        return {}


def test_should_trigger_ai_escalation_thresholds_and_cooldown() -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    mission = {"mission_id": "m-1", "gpu_type": "nvidia-h100-80gb", "gpu_count": 8, "attempt_count": 1}

    # Normal single miss stays $0 LLM
    stockout_opts = [{"zone": "europe-west4-a", "is_fallback": False, "consumption_path": "SPOT", "score": 20}]
    trigger, reason = vertex_advisor.should_trigger_ai_escalation(mission, stockout_opts, now, attempt_count=1)
    assert trigger is False
    assert reason == "below_threshold"

    # Immediate Quota=0 wall triggers at attempt >= 2
    quota_opts = [{"zone": "europe-west4-a", "is_fallback": False, "consumption_path": "QUOTA_INCREASE_NEEDED", "score": 35}]
    trigger_q, reason_q = vertex_advisor.should_trigger_ai_escalation(mission, quota_opts, now, attempt_count=2)
    assert trigger_q is True
    assert reason_q == "quota_wall"

    # Prolonged stockouts trigger at attempt >= 12
    trigger_p, reason_p = vertex_advisor.should_trigger_ai_escalation(mission, stockout_opts, now, attempt_count=12)
    assert trigger_p is True
    assert reason_p == "prolonged_no_match"

    # Cooldown suppresses repeat escalations within 12h
    cooled = dict(mission, last_ai_escalation_at=(now - timedelta(hours=3)).isoformat())
    trigger_c, reason_c = vertex_advisor.should_trigger_ai_escalation(cooled, quota_opts, now, attempt_count=20)
    assert trigger_c is False
    assert reason_c == "cooldown_active"


def test_vertex_gemini_rest_parsing_and_deterministic_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")
    mission = {
        "mission_id": "m-h100",
        "project_id": "enterprise-ai",
        "gpu_type": "nvidia-h100-80gb",
        "gpu_count": 8,
        "geo_constraint": "EU",
        "consumption_model": "ANY",
        "attempt_count": 12,
    }
    opts = [
        {
            "zone": "europe-west4-a",
            "gpu_type": "nvidia-h100-80gb",
            "gpu_display": "NVIDIA H100 (80GB)",
            "is_fallback": False,
            "machine_type": "a3-highgpu-8g",
            "consumption_path": "QUOTA_INCREASE_NEEDED",
            "score": 35,
            "quota_od_free": 0,
            "quota_spot_free": 0,
            "recent_stockouts_48h": 3,
            "est_hourly_usd": 94.76,
        }
    ]

    # 1. Mock live Vertex AI Gemini Flash JSON response
    gemini_json = {
        "root_cause": "QUOTA_EXHAUSTED",
        "headline": "H100 EU Quota=0 — Pivot to TPU v6e Trillium",
        "diagnosis": "All H100 zones in EU report quota=0 (0 free OD/Spot). Cloud TPU v6e Trillium (2x4) is available in europe-west4-a at $14.73/hr.",
        "recommended_pivots": [
            {
                "title": "Pivot to 8x Cloud TPU v6e Trillium (2x4) in europe-west4-a",
                "gpu_type": "tpu-v6e-trillium",
                "gpu_count": 8,
                "zone": "europe-west4-a",
                "consumption_model": "DWS_FLEX_START",
                "est_hourly_usd": 14.73,
                "why": "256GB HBM, bypasses H100 quota=0 wall, 80% lower hourly cost.",
            }
        ],
        "next_steps": ["Request NVIDIA_H100_GPUS quota uplift", "Or pivot hunt to tpu-v6e-trillium in europe-west4-a"],
    }

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}]}

    monkeypatch.setenv("ENABLE_VERTEX_AI_ESCALATION", "true")
    monkeypatch.setattr(vertex_advisor, "_get_vertex_access_token", lambda: "fake-adc-token")
    monkeypatch.setattr(vertex_advisor.httpx, "post", lambda *a, **kw: _FakeResp())

    advice = vertex_advisor.generate_escalation_advice(mission, opts, trigger_reason="quota_wall")
    assert advice["advisor_source"] == "vertex_ai:gemini-2.5-flash"
    assert advice["root_cause"] == "QUOTA_EXHAUSTED"
    assert advice["recommended_pivots"][0]["gpu_type"] == "tpu-v6e-trillium"

    # 2. Graceful deterministic fallback when Vertex AI is disabled
    monkeypatch.setenv("ENABLE_VERTEX_AI_ESCALATION", "false")
    fb_advice = vertex_advisor.generate_escalation_advice(mission, opts, trigger_reason="quota_wall")
    assert fb_advice["advisor_source"] == "deterministic_fallback"
    assert fb_advice["root_cause"] == "QUOTA_EXHAUSTED"
    assert any(p["gpu_type"] == "tpu-v6e-trillium" for p in fb_advice["recommended_pivots"])


def test_background_worker_triggers_ai_escalation_and_notifies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_DISABLE_LIVE_PRICING", "1")
    monkeypatch.setenv("ENABLE_VERTEX_AI_ESCALATION", "false")  # deterministic path for hermetic test

    now = datetime(2026, 12, 16, 14, 0, 0, tzinfo=timezone.utc)
    mission = {
        "mission_id": "m-stuck-1",
        "owner_email": "alice@example.com",
        "notify_email": "alice@example.com",
        "project_id": "enterprise-ai",
        "status": "ACTIVE",
        "gpu_type": "nvidia-h100-80gb",
        "gpu_count": 8,
        "consumption_model": "ANY",
        "geo_constraint": "EU",
        "allow_fallback": True,
        "action_mode": "NOTIFY_AND_PROPOSE",
        "min_score": 40,
        "attempt_count": 1,  # next check is #2 -> triggers quota_wall AI escalation!
        "poll_interval_seconds": 300,
        "expires_at": (now + timedelta(days=6)).isoformat(),
        "check_calendar_mode": False,
    }
    store = _FakeMissionStore(mission)

    monkeypatch.setattr(
        background_worker,
        "run_gpu_hunt",
        lambda **kw: {
            "all_options": [
                {
                    "zone": "europe-west4-a",
                    "region": "europe-west4",
                    "gpu_type": "nvidia-h100-80gb",
                    "gpu_display": "NVIDIA H100 (80GB)",
                    "is_fallback": False,
                    "machine_type": "a3-highgpu-8g",
                    "total_gpus": 8,
                    "vm_count": 1,
                    "consumption_path": "QUOTA_INCREASE_NEEDED",
                    "approval_type": "Google Approval Required",
                    "score": 35,
                    "quota_od_free": 0,
                    "quota_spot_free": 0,
                    "recent_stockouts_48h": 0,
                    "est_hourly_usd": 94.76,
                }
            ]
        },
    )

    sent_notifs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        background_worker,
        "send_and_log_notification",
        lambda **kw: sent_notifs.append(kw) or {"ok": True, "provider": "slack"},
    )

    res = background_worker.evaluate_mission_once(store, mission, now_dt=now)
    assert res["outcome"] == "AI_ESCALATION"
    assert res["ai_escalation"]["root_cause"] == "QUOTA_EXHAUSTED"
    assert store.missions["m-stuck-1"]["unread_alert"] is True
    assert store.missions["m-stuck-1"]["last_ai_escalation_at"] == now.isoformat()
    assert any(ev["event_type"] == "AI_ESCALATION" for ev in store.events)
    assert len(sent_notifs) == 1
    assert sent_notifs[0]["event_type"] == "AI_ESCALATION"
    assert "AI Advisor Pivot:" in sent_notifs[0]["headline"]

    # On-demand analyze_mission_with_ai works cleanly too
    on_demand = background_worker.analyze_mission_with_ai(
        store,
        mission_id="m-stuck-1",
        owner_email="alice@example.com",
        notify_channels=True,
    )
    assert on_demand["ai_escalation"]["trigger_reason"] == "on_demand"
    assert len(sent_notifs) == 2
