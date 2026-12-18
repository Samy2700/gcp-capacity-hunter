"""
Vertex AI (Gemini Flash) Escalation Brain for the 7-Day Background Capacity Hunter.

Design principles:
- Normal 5-minute background ticks stay $0 LLM (100% deterministic).
- Gemini 2.5 Flash on Vertex AI wakes up ONLY on notable stuck/blocker events:
  1. Repeated misses (default: >= 12 attempts, or ~1h on 5m polling),
  2. Immediate Quota=0 wall (>= 2 attempts where all primary candidates require quota uplift), or
  3. Explicit on-demand user invocation (`analyze_mission_with_ai`).
- Uses the Cloud Run service account's IAM ADC (zero API keys; all telemetry stays inside
  the customer's GCP project perimeter).
- Gracefully falls back to deterministic catalog/pricing pivot analysis if Vertex AI is
  disabled (`ENABLE_VERTEX_AI_ESCALATION=false`) or unreachable.
"""

from datetime import datetime, timedelta, timezone
import json
import os
from typing import Any

import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
import httpx

from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape
from gpu_hunter_mcp.pricing import estimate_hourly_cost

DEFAULT_VERTEX_MODEL = "gemini-2.5-flash"
DEFAULT_VERTEX_LOCATION = "europe-west1"
DEFAULT_MIN_MISSES = 12
DEFAULT_COOLDOWN_HOURS = 12


def is_vertex_ai_enabled() -> bool:
    return os.getenv("ENABLE_VERTEX_AI_ESCALATION", "true").strip().lower() not in ("0", "false", "no", "off")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def should_trigger_ai_escalation(
    mission: dict[str, Any],
    all_options: list[dict[str, Any]],
    now_dt: datetime,
    *,
    attempt_count: int | None = None,
) -> tuple[bool, str]:
    """
    Decides whether a NO_MATCH background tick should invoke the Vertex AI escalation brain.
    Returns (should_trigger, reason_code).
    """
    attempts = int(attempt_count if attempt_count is not None else (mission.get("attempt_count") or 0))
    cooldown_hours = max(1, int(os.getenv("AI_ESCALATION_COOLDOWN_HOURS", str(DEFAULT_COOLDOWN_HOURS)) or DEFAULT_COOLDOWN_HOURS))
    min_misses = max(1, int(os.getenv("AI_ESCALATION_MIN_MISSES", str(DEFAULT_MIN_MISSES)) or DEFAULT_MIN_MISSES))

    last_ai = _parse_iso(mission.get("last_ai_escalation_at"))
    if last_ai and now_dt < (last_ai + timedelta(hours=cooldown_hours)):
        return False, "cooldown_active"

    # Immediate Quota=0 wall detection (don't wait 12 checks to tell the user quota is 0)
    primary_opts = [o for o in all_options if not o.get("is_fallback")]
    if attempts >= 2 and primary_opts and all(o.get("consumption_path") == "QUOTA_INCREASE_NEEDED" for o in primary_opts):
        return True, "quota_wall"

    # Stuck / prolonged stockout or budget mismatch
    if attempts >= min_misses:
        return True, "prolonged_no_match"

    return False, "below_threshold"


def _build_deterministic_advice(
    mission: dict[str, Any],
    all_options: list[dict[str, Any]],
    calendar_windows: list[dict[str, Any]] | None = None,
    trigger_reason: str = "on_demand",
) -> dict[str, Any]:
    """Deterministic fallback pivot engine (0ms, zero external deps, full TPU/GPU/pricing awareness)."""
    gpu_type = str(mission.get("gpu_type") or "nvidia-h100-80gb")
    gpu_count = int(mission.get("gpu_count") or 1)
    geo = str(mission.get("geo_constraint") or "GLOBAL")
    max_hourly = mission.get("max_hourly_usd")
    project_id = str(mission.get("project_id") or "")
    spec = GPU_CATALOG.get(gpu_type)

    primary_opts = [o for o in all_options if not o.get("is_fallback")]
    fallback_opts = [o for o in all_options if o.get("is_fallback")]

    all_quota_blocked = bool(primary_opts) and all(o.get("consumption_path") == "QUOTA_INCREASE_NEEDED" for o in primary_opts)
    any_stockout = any(int(o.get("recent_stockouts_48h") or 0) > 0 for o in primary_opts)
    budget_blocked = (
        max_hourly is not None
        and bool(primary_opts)
        and all(float(o.get("est_hourly_usd") or 0) > float(max_hourly) for o in primary_opts)
    )

    if all_quota_blocked:
        root_cause = "QUOTA_EXHAUSTED"
        headline = f"Quota=0 Blocker on {gpu_count}x {spec.display_name if spec else gpu_type} ({geo})"
        diagnosis = (
            f"All {len(primary_opts)} candidate zones in {geo} for {gpu_count}x {gpu_type} require a GCP quota uplift "
            f"({spec.od_quota_metric if spec else 'GPU quota'}). Background polling alone cannot bypass regional quota=0."
        )
    elif budget_blocked:
        root_cause = "BUDGET_TOO_TIGHT"
        lowest = min(float(o.get("est_hourly_usd") or 0) for o in primary_opts)
        headline = f"Budget Cap (${float(max_hourly):.2f}/hr) Below Live VM Cost (${lowest:.2f}/hr)"
        diagnosis = (
            f"Candidate zones for {gpu_count}x {gpu_type} in {geo} start at ${lowest:.2f}/hr (including host vCPU + RAM), "
            f"exceeding your ${float(max_hourly):.2f}/hr cap. Switch to Spot/DWS Flex-Start, Cloud TPUs, or raise the budget cap."
        )
    elif any_stockout:
        root_cause = "REGIONAL_STOCKOUT"
        headline = f"Persistent Stockouts on {gpu_count}x {spec.display_name if spec else gpu_type} ({geo})"
        diagnosis = (
            f"Target zones in {geo} show recent ZONE_RESOURCE_POOL_EXHAUSTED events or low Spot obtainability. "
            "Consider pivoting to an open fallback GPU/Cloud TPU family, DWS Flex-Start, or a nearby region."
        )
    else:
        root_cause = "MIXED"
        headline = f"No Matching Capacity Yet for {gpu_count}x {spec.display_name if spec else gpu_type} ({geo})"
        diagnosis = (
            f"No zone in {geo} met your criteria (model={mission.get('consumption_model', 'ANY')}, "
            f"min_score={mission.get('min_score', 40)}). Below are the strongest live and catalog pivot options."
        )

    pivots: list[dict[str, Any]] = []
    # 1. Include any live self-service fallback options already discovered in this hunt
    for opt in fallback_opts:
        if str(opt.get("approval_type") or "").startswith("Self-Service") and len(pivots) < 2:
            pivots.append(
                {
                    "title": f"Pivot to {opt['total_gpus']}x {opt['gpu_display']} in {opt['zone']} ({opt['consumption_path']})",
                    "gpu_type": opt["gpu_type"],
                    "gpu_count": int(opt["total_gpus"]),
                    "zone": opt["zone"],
                    "consumption_model": opt["consumption_path"],
                    "est_hourly_usd": float(opt["est_hourly_usd"]),
                    "why": f"Live self-service capacity available now (score {opt['score']}, ${float(opt['est_hourly_usd']):.2f}/hr incl. vCPU+RAM).",
                }
            )

    # 2. Add catalog fallbacks (including Cloud TPUs!) with regional SKU pricing
    rep_region = {"EU": "europe-west4", "US": "us-central1", "APAC": "asia-northeast1"}.get(geo, "us-central1")
    seen_types = {p["gpu_type"] for p in pivots}
    if spec:
        for fb_slug in spec.fallbacks:
            if len(pivots) >= 3 or fb_slug in seen_types:
                continue
            fb = GPU_CATALOG.get(fb_slug)
            if not fb:
                continue
            fb_shape = resolve_machine_shape(fb, gpu_count)
            fb_model = "DWS_FLEX_START" if fb.supports_calendar_mode else "SPOT"
            fb_cost = estimate_hourly_cost(fb, fb_shape, region=rep_region, consumption_model=fb_model, live_lookup=False)
            fb_zone = fb.supported_zones[0] if fb.supported_zones else f"{rep_region}-a"
            if fb.supported_zones and geo == "EU":
                eu_zones = [z for z in fb.supported_zones if z.startswith("europe-")]
                if eu_zones:
                    fb_zone = eu_zones[0]
            pivots.append(
                {
                    "title": f"Pivot to {fb_shape.total_gpus}x {fb.display_name} ({fb_shape.machine_type})",
                    "gpu_type": fb.slug,
                    "gpu_count": fb_shape.total_gpus,
                    "zone": fb_zone,
                    "consumption_model": fb_model,
                    "est_hourly_usd": fb_cost["total_hourly_usd"],
                    "why": (
                        f"Uses separate quota pool ({fb.od_quota_metric}); est. ${fb_cost['total_hourly_usd']:.2f}/hr via {fb_model}."
                    ),
                }
            )
            seen_types.add(fb_slug)

    next_steps: list[str] = []
    if all_quota_blocked and spec:
        next_steps.append(
            f"Request quota uplift for {spec.od_quota_metric} (or {spec.spot_quota_metric}) in GCP Console: "
            f"https://console.cloud.google.com/iam-admin/quotas?project={project_id}&metric={spec.od_quota_metric}"
        )
    if calendar_windows:
        w0 = calendar_windows[0]
        next_steps.append(
            f"Calendar Mode window open in {w0.get('zone') or w0.get('region')} starting {w0.get('start_time')}."
        )
    if pivots:
        p0 = pivots[0]
        next_steps.append(
            f"In Claude or Antigravity, say: \"Pivot my hunt to {p0['gpu_count']}x {p0['gpu_type']} in {geo} ({p0['consumption_model']}).\""
        )
    next_steps.append("Or keep this 7-day mission running — Cloud Scheduler will continue watching every 5 minutes.")

    return {
        "root_cause": root_cause,
        "headline": headline,
        "diagnosis": diagnosis,
        "recommended_pivots": pivots[:3],
        "next_steps": next_steps[:4],
        "advisor_source": "deterministic_fallback",
        "trigger_reason": trigger_reason,
    }


def _get_vertex_access_token() -> str | None:
    try:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not creds.valid or not creds.token:
            creds.refresh(GoogleAuthRequest())
        return str(creds.token) if creds.token else None
    except Exception:
        return None


def _vertex_endpoint_url(project_id: str, location: str, model: str) -> str:
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    return (
        f"https://{host}/v1/projects/{project_id}"
        f"/locations/{location}/publishers/google/models/{model}:generateContent"
    )


def _call_vertex_gemini_json(
    project_id: str,
    location: str,
    model: str,
    prompt_payload: dict[str, Any],
    *,
    timeout_seconds: float = 20.0,
) -> tuple[dict[str, Any] | None, str, str]:
    """
    Calls Vertex AI Gemini generateContent REST API with IAM ADC and strict JSON output.
    Automatically handles `global` vs regional endpoints and falls back cleanly across
    current Gemini Flash publisher IDs if a project/region returns HTTP 404.
    Returns (parsed_json_or_None, resolved_model, resolved_location).
    """
    token = _get_vertex_access_token()
    if not token or not project_id:
        return None, model, location

    system_instruction = (
        "You are Capacity Advisor, a Principal Google Cloud AI Infrastructure Architect inside an autonomous "
        "7-day GPU/TPU capacity hunting worker. Analyze the live mission telemetry (quotas, 48h stockouts, "
        "Spot obtainability, Calendar Mode windows, historical zone hit-rate memory by UTC hour if present, "
        "and candidate fallback GPUs/Cloud TPUs with true VM hourly costs). "
        "Respond ONLY with valid JSON matching this exact schema: "
        '{"root_cause": "QUOTA_EXHAUSTED|REGIONAL_STOCKOUT|BUDGET_TOO_TIGHT|MIXED", '
        '"headline": "concise <=90 char alert title", '
        '"diagnosis": "2-sentence plain-English explanation citing real numbers from telemetry", '
        '"recommended_pivots": [{"title": "...", "gpu_type": "catalog_slug", "gpu_count": 8, '
        '"zone": "zone-name", "consumption_model": "SPOT|DWS_FLEX_START|ON_DEMAND", "est_hourly_usd": 15.0, "why": "..."}], '
        '"next_steps": ["concrete step 1", "concrete step 2"]}. '
        "Never invent quota numbers or unsupported slugs; only recommend slugs present in candidate_fallbacks or top_options."
    )

    body = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [
            {
                "role": "user",
                "parts": [{"text": json.dumps(prompt_payload, default=str)}],
            }
        ],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 4096,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingBudget": 256},
        },
    }

    candidates_to_try: list[tuple[str, str]] = []
    for pair in (
        (location, model),
        ("global", model),
        ("global", "gemini-3-flash-preview"),
        ("global", "gemini-2.5-flash"),
        ("us-central1", "gemini-2.5-flash"),
    ):
        if pair not in candidates_to_try:
            candidates_to_try.append(pair)

    for loc, mod in candidates_to_try:
        url = _vertex_endpoint_url(project_id, loc, mod)
        try:
            resp = httpx.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=timeout_seconds,
            )
            if resp.status_code == 404:
                continue
            if resp.status_code != 200:
                return None, mod, loc
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                continue
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            raw_text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
            if not raw_text:
                raw_text = "".join(str(p.get("text") or "") for p in parts).strip()
            if not raw_text:
                continue
            if raw_text.startswith("```"):
                raw_text = raw_text.strip("`").lstrip("json").strip()
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict) and parsed.get("diagnosis"):
                return parsed, mod, loc
        except Exception:
            continue
    return None, model, location


def generate_escalation_advice(
    mission: dict[str, Any],
    all_options: list[dict[str, Any]],
    calendar_windows: list[dict[str, Any]] | None = None,
    *,
    trigger_reason: str = "on_demand",
    historical_stats: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Generates an intelligent AI escalation advisory for a stuck or blocked mission.
    Uses Vertex AI Gemini Flash when enabled & reachable, falling back cleanly to deterministic advice.
    """
    deterministic = _build_deterministic_advice(
        mission=mission,
        all_options=all_options,
        calendar_windows=calendar_windows,
        trigger_reason=trigger_reason,
    )
    if not is_vertex_ai_enabled():
        return deterministic

    project_id = str(os.getenv("VERTEX_AI_PROJECT_ID") or mission.get("project_id") or os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()
    location = str(os.getenv("VERTEX_AI_LOCATION") or DEFAULT_VERTEX_LOCATION).strip()
    model = str(os.getenv("VERTEX_AI_MODEL") or DEFAULT_VERTEX_MODEL).strip()

    compact_opts = [
        {
            "zone": o.get("zone"),
            "gpu_type": o.get("gpu_type"),
            "resource_category": o.get("resource_category", "GPU"),
            "is_fallback": o.get("is_fallback"),
            "machine_type": o.get("machine_type"),
            "consumption_path": o.get("consumption_path"),
            "score": o.get("score"),
            "quota_od_free": o.get("quota_od_free"),
            "quota_spot_free": o.get("quota_spot_free"),
            "recent_stockouts_48h": o.get("recent_stockouts_48h"),
            "spot_obtainability": o.get("spot_obtainability"),
            "est_hourly_usd": o.get("est_hourly_usd"),
            "cost_breakdown": o.get("cost_breakdown"),
        }
        for o in all_options[:5]
    ]

    prompt_payload = {
        "mission": {
            "mission_id": mission.get("mission_id"),
            "project_id": mission.get("project_id"),
            "gpu_type": mission.get("gpu_type"),
            "gpu_count": mission.get("gpu_count"),
            "consumption_model": mission.get("consumption_model"),
            "geo_constraint": mission.get("geo_constraint"),
            "max_hourly_usd": mission.get("max_hourly_usd"),
            "attempt_count": mission.get("attempt_count"),
            "action_mode": mission.get("action_mode"),
        },
        "trigger_reason": trigger_reason,
        "top_options": compact_opts,
        "calendar_windows": (calendar_windows or [])[:4],
        "historical_zone_memory": (historical_stats or [])[:6],
        "candidate_fallbacks": deterministic["recommended_pivots"],
    }

    ai_json, resolved_model, resolved_location = _call_vertex_gemini_json(
        project_id=project_id,
        location=location,
        model=model,
        prompt_payload=prompt_payload,
    )
    if not ai_json:
        return deterministic

    pivots = ai_json.get("recommended_pivots")
    if not isinstance(pivots, list) or not pivots:
        pivots = deterministic["recommended_pivots"]
    steps = ai_json.get("next_steps")
    if not isinstance(steps, list) or not steps:
        steps = deterministic["next_steps"]

    return {
        "root_cause": str(ai_json.get("root_cause") or deterministic["root_cause"]),
        "headline": str(ai_json.get("headline") or deterministic["headline"])[:120],
        "diagnosis": str(ai_json.get("diagnosis") or deterministic["diagnosis"]),
        "recommended_pivots": pivots[:3],
        "next_steps": [str(s) for s in steps[:4]],
        "advisor_source": f"vertex_ai:{resolved_model}",
        "vertex_location": resolved_location,
        "trigger_reason": trigger_reason,
    }


def format_escalation_notification(
    mission: dict[str, Any],
    advice: dict[str, Any],
) -> tuple[str, str, list[tuple[str, str]], list[str]]:
    """Formats AI escalation advice into (headline, summary, facts, next_steps) for Slack/Chat/Email."""
    headline = f"AI Advisor Pivot: {advice.get('headline', 'Capacity Recommendation')}"
    summary = str(advice.get("diagnosis") or "")
    facts: list[tuple[str, str]] = [
        ("Mission ID", str(mission.get("mission_id") or "")),
        ("Target", f"{mission.get('gpu_count')}x {mission.get('gpu_type')} ({mission.get('geo_constraint', 'GLOBAL')})"),
        ("Root Cause", str(advice.get("root_cause") or "MIXED")),
        ("Advisor Engine", str(advice.get("advisor_source") or "vertex_ai")),
    ]
    for idx, p in enumerate((advice.get("recommended_pivots") or [])[:3], start=1):
        hr = p.get("est_hourly_usd")
        hr_str = f" (~${float(hr):.2f}/hr)" if hr is not None else ""
        facts.append(
            (
                f"Pivot #{idx}",
                f"{p.get('title', p.get('gpu_type'))}{hr_str} — {p.get('why', '')}",
            )
        )
    next_steps = [str(s) for s in (advice.get("next_steps") or [])]
    return headline, summary, facts, next_steps
