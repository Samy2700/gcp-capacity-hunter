"""
Hybrid Local + Cloud MCP Server for the Capacity Hunter Antigravity Plugin.

100% Python 3 Standard Library at import & runtime for Cloud Agent + Advisor tools
(zero pip dependencies required to boot inside Antigravity!).

- Advisor Brain Tools (instant, offline-capable):
  - `recommend_gpu_architecture`: VRAM / KV-cache sizing, machine shape mapping,
    cost modeling, and Spot vs. DWS Flex-Start vs. Calendar Mode strategy.
  - `diagnose_capacity_blockers`: Diagnoses quota=0 vs. stockout walls with exact
    GCP quota metrics, Console deep-links, fallback GPUs, and 7-day hunt configs.
- Mode 1 (Instant Local ADC, zero deploy when `google-cloud-compute` is installed):
  - `hunt_gpu_capacity`, `check_future_capacity` directly via local `gcloud` ADC.
- Mode 2 (7-Day Autonomous Cloud Agent, zero local pip deps):
  - Connects to your deployed Capacity Hunter v2 Cloud Run / API Gateway server
    (sharing `~/.config/capacity-hunter/cloud_connection.json` with the Side-Pane UI)
    to run live hunts, 7-day background missions, Slack/Chat alerts, and $0 proposals.
"""

import base64
import hashlib
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from typing import Any, Callable, Optional
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener
import webbrowser

from gpu_hunter_mcp.catalog import GPU_CATALOG, GPUSpec, resolve_machine_shape
from gpu_hunter_mcp.mcp_apps import (
    MCP_APP_RESOURCES,
    MISSIONS_PANE_TOOL_META,
    MISSIONS_TOOL_META,
    SCORECARD_TOOL_META,
)
from gpu_hunter_mcp.pricing import estimate_hourly_cost

MCP_SERVER_NAME = "Capacity-Hunter"
MCP_SERVER_VERSION = "2.3.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

# Optional lazy hooks so local ADC mode works when google-cloud-compute is installed,
# and unit tests can cleanly monkeypatch `local_mcp.run_gpu_hunt` / `run_calendar_mode_check`.
try:
    from gpu_hunter_mcp.gcp_collector import run_calendar_mode_check, run_gpu_hunt
except Exception:
    run_gpu_hunt = None  # type: ignore[assignment]
    run_calendar_mode_check = None  # type: ignore[assignment]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def get_plugin_config_path() -> Path:
    """
    Canonical config path shared by BOTH the Antigravity MCP server and the AuxPane Side-Pane UI.
    Tests may override via CAPACITY_HUNTER_CONFIG_DIR.
    """
    override = os.getenv("CAPACITY_HUNTER_CONFIG_DIR", "").strip()
    if override:
        return Path(override) / "cloud_connection.json"
    return Path.home() / ".config" / "capacity-hunter" / "cloud_connection.json"


def _legacy_sidecar_config_paths() -> list[Path]:
    candidates: list[Path] = []
    for env_key in ("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "PLUGIN_DATA"):
        val = os.getenv(env_key, "").strip()
        if val:
            candidates.append(Path(val) / "cloud_connection.json")
    candidates.append(
        Path.home()
        / ".gemini"
        / "jetski"
        / "sidecar_data"
        / "capacity-hunter"
        / "capacity_hunter_ui"
        / "data"
        / "cloud_connection.json"
    )
    return candidates


def load_cloud_config() -> dict[str, Any]:
    path = get_plugin_config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("base_url"):
                return data
        except Exception:
            pass
    # Seamless migration if the user previously connected from an older Side-Pane build
    if not os.getenv("CAPACITY_HUNTER_CONFIG_DIR", "").strip():
        for legacy in _legacy_sidecar_config_paths():
            if legacy.exists():
                try:
                    data = json.loads(legacy.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("base_url"):
                        save_cloud_config(data)
                        return data
                except Exception:
                    continue
    return {}


def save_cloud_config(cfg: dict[str, Any]) -> dict[str, Any]:
    path = get_plugin_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return cfg


def clear_cloud_config() -> None:
    path = get_plugin_config_path()
    if path.exists():
        path.unlink()


def detect_default_gcp_project() -> str:
    cfg = load_cloud_config()
    if cfg.get("project_id"):
        return str(cfg["project_id"]).strip()
    for env_name in ("GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT"):
        val = os.getenv(env_name, "").strip()
        if val:
            return val
    try:
        out = subprocess.check_output(
            ["gcloud", "config", "get-value", "project"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        if out and out != "(unset)":
            return out
    except Exception:
        pass
    return ""


def _resolve_project(project_id: str) -> str:
    resolved = (project_id or "").strip() or detect_default_gcp_project()
    if not resolved:
        raise ValueError(
            "No GCP project_id provided and no default gcloud project found. "
            "Pass project_id explicitly, run `gcloud config set project <PROJECT_ID>`, "
            "or connect your Cloud Agent via connect_cloud_agent()."
        )
    return resolved


def _validate_base_url(url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if clean.endswith("/mcp"):
        clean = clean[:-4]
    parsed = urlparse(clean)
    if parsed.scheme not in ("https", "http"):
        raise ValueError("Cloud URL must start with https:// (or http://localhost for local dev).")
    if parsed.scheme == "http" and (parsed.hostname or "") not in ("127.0.0.1", "localhost"):
        raise ValueError("Only https:// is allowed for non-local Capacity Hunter servers.")
    if not parsed.netloc:
        raise ValueError("Invalid Capacity Hunter server URL.")
    return clean


def _get_gcloud_id_token(audience: str | None = None) -> str:
    cmd = ["gcloud", "auth", "print-identity-token"]
    if audience:
        cmd.append(f"--audiences={audience}")
    try:
        return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=10).strip()
    except Exception:
        return subprocess.check_output(
            ["gcloud", "auth", "print-identity-token"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        ).strip()


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _run_oauth_pkce_browser_login(base_url: str, *, timeout_seconds: int = 120) -> dict[str, Any]:
    """
    Runs RFC 7636 PKCE + RFC 7591 Dynamic Client Registration + RFC 8252 loopback callback
    against a Capacity Hunter OAuth 2.1 / Corporate OIDC SSO server (pure Python stdlib).
    """
    captured: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            captured["code"] = (qs.get("code") or [""])[0]
            captured["state"] = (qs.get("state") or [""])[0]
            captured["error"] = (qs.get("error") or [""])[0]
            body = (
                b"<html><body style='font-family:system-ui;padding:32px;'>"
                b"<h2>Capacity Hunter Connected!</h2>"
                b"<p>You can close this tab and return to Google Antigravity.</p></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    httpd.timeout = timeout_seconds
    port = httpd.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    try:
        reg_body = json.dumps(
            {
                "client_name": "Capacity Hunter Antigravity Plugin",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            }
        ).encode("utf-8")
        reg_req = Request(
            f"{base_url}/oauth/register",
            data=reg_body,
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        with build_opener().open(reg_req, timeout=20) as resp:
            reg = json.loads(resp.read().decode("utf-8"))
        client_id = str(reg.get("client_id") or "")
        if not client_id:
            raise RuntimeError("OAuth Dynamic Client Registration did not return a client_id.")

        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(24)
        auth_url = f"{base_url}/oauth/authorize?" + urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "scope": "mcp:tools offline_access",
            }
        )
        webbrowser.open(auth_url)
        httpd.handle_request()

        if captured.get("error"):
            raise RuntimeError(f"OAuth SSO authorization denied: {captured['error']}")
        if not captured.get("code") or captured.get("state") != state:
            raise RuntimeError(
                f"Did not complete OAuth SSO login within {timeout_seconds}s. Authorize URL: {auth_url}"
            )

        tok_form = urlencode(
            {
                "grant_type": "authorization_code",
                "code": captured["code"],
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
            }
        ).encode("utf-8")
        tok_req = Request(
            f"{base_url}/oauth/token",
            data=tok_form,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        with build_opener().open(tok_req, timeout=20) as resp:
            tokens = json.loads(resp.read().decode("utf-8"))
        return {
            "client_id": client_id,
            "access_token": str(tokens.get("access_token") or ""),
            "refresh_token": str(tokens.get("refresh_token") or ""),
        }
    finally:
        httpd.server_close()


class CloudAgentClient:
    """
    Pure Python stdlib HTTP client for Capacity Hunter v2 Cloud Run / API Gateway servers.
    Supports Passcode session login, OAuth 2.1 PKCE Corporate SSO (Google/Okta), and gcloud IAM tokens.
    """

    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.cfg = cfg if cfg is not None else load_cloud_config()
        self.base_url = str(self.cfg.get("base_url") or "").strip().rstrip("/")
        self.auth_type = str(self.cfg.get("auth_type") or "passcode").strip().lower()
        self.owner_email = str(self.cfg.get("owner_email") or "").strip().lower()
        self.access_code = str(self.cfg.get("access_code") or "").strip()
        self.session_cookie = str(self.cfg.get("session_cookie") or "").strip()
        self.oauth_client_id = str(self.cfg.get("oauth_client_id") or "").strip()
        self.oauth_access_token = str(self.cfg.get("oauth_access_token") or "").strip()
        self.oauth_refresh_token = str(self.cfg.get("oauth_refresh_token") or "").strip()

    @property
    def is_connected(self) -> bool:
        return bool(self.base_url)

    def _refresh_oauth_token(self) -> str:
        if not (self.oauth_refresh_token and self.oauth_client_id):
            raise RuntimeError(
                "OAuth SSO session expired and no refresh token is stored. "
                "Call connect_cloud_agent(base_url, auth_type='oauth_sso') to sign in again."
            )
        form = urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": self.oauth_refresh_token,
                "client_id": self.oauth_client_id,
            }
        ).encode("utf-8")
        req = Request(
            f"{self.base_url}/oauth/token",
            data=form,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        try:
            with build_opener().open(req, timeout=20) as resp:
                tokens = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            raise RuntimeError(
                f"OAuth SSO token refresh failed (HTTP {exc.code}). Re-run connect_cloud_agent(base_url, auth_type='oauth_sso')."
            ) from exc
        new_access = str(tokens.get("access_token") or "")
        new_refresh = str(tokens.get("refresh_token") or self.oauth_refresh_token)
        if not new_access:
            raise RuntimeError("OAuth SSO token refresh did not return an access_token.")
        self.oauth_access_token = new_access
        self.oauth_refresh_token = new_refresh
        updated = dict(self.cfg)
        updated["oauth_access_token"] = new_access
        updated["oauth_refresh_token"] = new_refresh
        save_cloud_config(updated)
        return new_access

    def _login_with_passcode(self) -> str:
        if not (self.owner_email and self.access_code):
            raise RuntimeError(
                "Cloud connection is missing owner_email or access_code. "
                "Call connect_cloud_agent() in chat or connect in the Capacity Hunter Side-Pane."
            )
        jar = CookieJar()
        opener = build_opener(HTTPCookieProcessor(jar), _NoRedirect())
        try:
            with opener.open(Request(f"{self.base_url}/login", method="GET"), timeout=30) as resp:
                html = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            raise RuntimeError(f"GET /login failed (HTTP {exc.code}).") from exc

        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        csrf_token = m.group(1) if m else ""
        form = urlencode(
            {
                "email": self.owner_email,
                "passcode": self.access_code,
                "csrf_token": csrf_token,
            }
        ).encode("utf-8")
        req = Request(
            f"{self.base_url}/login",
            data=form,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with opener.open(req, timeout=30):
                pass
        except HTTPError as exc:
            if exc.code not in (301, 302, 303, 307, 308):
                if exc.code == 401:
                    raise RuntimeError(
                        "Sign-in rejected (HTTP 401 — Connector Access Code invalid or rotated). "
                        "Call connect_cloud_agent(base_url, owner_email, access_code) with your latest Access Code "
                        "(or reconnect in the Capacity Hunter Side-Pane Tab 2)."
                    ) from exc
                raise RuntimeError(f"Sign-in failed (HTTP {exc.code}).") from exc

        cookie_val = ""
        for c in jar:
            if c.name == "gpu_hunter_session":
                cookie_val = c.value
                break
        if not cookie_val:
            raise RuntimeError(
                "Sign-in rejected by Capacity Hunter server. Verify your authorized email and Connector Access Code."
            )
        self.session_cookie = cookie_val
        updated = dict(self.cfg)
        updated["session_cookie"] = cookie_val
        save_cloud_config(updated)
        return cookie_val

    def _raw_request(self, method: str, path: str, json_body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {"Accept": "application/json"}
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        if self.auth_type == "iam":
            headers["Authorization"] = f"Bearer {_get_gcloud_id_token(self.base_url)}"
        elif self.auth_type == "oauth_sso" and self.oauth_access_token:
            headers["Authorization"] = f"Bearer {self.oauth_access_token}"
        elif self.session_cookie:
            headers["Cookie"] = f"gpu_hunter_session={self.session_cookie}"

        req = Request(url, data=data, method=method, headers=headers)
        try:
            with build_opener().open(req, timeout=90) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    payload = json.loads(raw) if raw.strip() else {}
                except Exception:
                    payload = {"raw": raw[:400]}
                return resp.status, payload if isinstance(payload, dict) else {"data": payload}
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw.strip() else {}
            except Exception:
                payload = {"detail": raw[:400]}
            return exc.code, payload if isinstance(payload, dict) else {"detail": str(payload)}

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.is_connected:
            raise RuntimeError(
                "7-Day Background Cloud Agent is not connected yet. "
                "Call connect_cloud_agent(base_url, owner_email, access_code) in chat or connect via the Side-Pane."
            )
        if self.auth_type == "passcode" and not self.session_cookie:
            self._login_with_passcode()

        status, payload = self._raw_request(method, path, json_body)
        if status == 401 and self.auth_type == "passcode":
            self._login_with_passcode()
            status, payload = self._raw_request(method, path, json_body)
        elif status == 401 and self.auth_type == "oauth_sso":
            self._refresh_oauth_token()
            status, payload = self._raw_request(method, path, json_body)

        if status >= 400:
            detail = payload.get("detail") or payload.get("error") or str(payload)
            raise RuntimeError(f"Cloud Agent HTTP {status}: {detail}")
        return payload


def _not_connected_payload(feature: str) -> dict[str, Any]:
    return {
        "cloud_agent_required": True,
        "mode": "local_adc",
        "feature": feature,
        "message": (
            f"'{feature}' requires your 7-Day Background Cloud Agent (Cloud Run + Cloud Scheduler + Firestore). "
            "Connect in chat using connect_cloud_agent(base_url, owner_email, access_code), "
            "or open the Capacity Hunter Side-Pane -> '7-Day Hunts' tab."
        ),
    }


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


def get_plugin_status() -> dict[str, Any]:
    """
    Returns Capacity Hunter Antigravity Plugin status: active mode (local_adc vs cloud_connected),
    detected default GCP project, and whether the 7-day autonomous Cloud Scheduler backend is connected.
    """
    cfg = load_cloud_config()
    connected = bool(cfg.get("base_url"))
    return {
        "mode": "cloud_connected" if connected else "local_adc",
        "default_project": detect_default_gcp_project(),
        "config_path": str(get_plugin_config_path()),
        "cloud_agent": {
            "connected": connected,
            "base_url": cfg.get("base_url", ""),
            "auth_type": cfg.get("auth_type", ""),
            "owner_email": cfg.get("owner_email", ""),
        },
        "capabilities": {
            "architecture_and_sizing_advisor": True,
            "blocker_and_quota_diagnostics": True,
            "instant_local_gpu_hunt": True,
            "calendar_mode_forecasting": True,
            "workspace_iac_patching": True,
            "background_7day_hunts": connected,
            "approval_gated_provisioning": connected,
        },
    }


def connect_cloud_agent(
    base_url: str,
    owner_email: str = "",
    access_code: str = "",
    auth_type: str = "passcode",
    project_id: str = "",
    oauth_access_token: str = "",
    oauth_refresh_token: str = "",
    oauth_client_id: str = "",
) -> dict[str, Any]:
    """
    Connects the Antigravity Plugin (both Chat MCP and Side-Pane UI) to your deployed Capacity Hunter v2
    Cloud Run / API Gateway server.
    Supports:
      - auth_type='passcode': authorized email + Connector Access Code
      - auth_type='oauth_sso': OAuth 2.1 + PKCE Corporate Google/Okta SSO (opens browser sign-in, or accepts pre-issued tokens)
      - auth_type='iam': gcloud identity token (private IAM Cloud Run)
    """
    clean_url = _validate_base_url(base_url)
    resolved_auth = (auth_type or "passcode").strip().lower()
    cfg: dict[str, Any] = {
        "base_url": clean_url,
        "auth_type": resolved_auth,
        "owner_email": (owner_email or "").strip().lower(),
        "access_code": (access_code or "").strip(),
        "project_id": (project_id or "").strip(),
        "session_cookie": "",
        "oauth_client_id": (oauth_client_id or "").strip(),
        "oauth_access_token": (oauth_access_token or "").strip(),
        "oauth_refresh_token": (oauth_refresh_token or "").strip(),
    }
    if resolved_auth == "oauth_sso" and not cfg["oauth_access_token"]:
        toks = _run_oauth_pkce_browser_login(clean_url)
        cfg["oauth_client_id"] = toks["client_id"]
        cfg["oauth_access_token"] = toks["access_token"]
        cfg["oauth_refresh_token"] = toks["refresh_token"]

    client = CloudAgentClient(cfg)
    me = client.request("GET", "/api/me")
    if me.get("default_project") and not cfg["project_id"]:
        cfg["project_id"] = str(me["default_project"])
    if me.get("email") and not cfg["owner_email"]:
        cfg["owner_email"] = str(me["email"])
    cfg["session_cookie"] = client.session_cookie
    save_cloud_config(cfg)
    return {
        "connected": True,
        "base_url": clean_url,
        "auth_type": resolved_auth,
        "server_info": me,
    }


def _estimate_required_vram_gb(
    workload_type: str,
    model_params_b: float,
    precision: str,
) -> tuple[float, str]:
    """Returns (estimated_total_vram_gb, formula_explanation)."""
    wl = (workload_type or "inference").strip().lower()
    prec = (precision or "bf16").strip().lower()
    bytes_per_param = {
        "fp32": 4.0,
        "fp16": 2.0,
        "bf16": 2.0,
        "fp8": 1.0,
        "int8": 1.0,
        "int4": 0.55,
        "awq": 0.55,
        "gptq": 0.55,
    }.get(prec, 2.0)

    weights_gb = model_params_b * bytes_per_param
    if wl in ("full_training", "pretraining", "training"):
        # Weights + fp32 master/AdamW states + gradients + activations (~16-18 B/param for BF16 AdamW)
        total = max(12.0, model_params_b * 18.0)
        note = f"Full training ({model_params_b:g}B params, {prec.upper()} + AdamW optimizer/gradients/activations ≈ {total:.0f} GB VRAM)."
    elif wl in ("lora", "qlora", "fine_tuning", "finetuning"):
        if prec in ("int4", "awq", "gptq") or wl == "qlora":
            total = max(12.0, model_params_b * 0.75 + 6.0)
            note = f"QLoRA fine-tuning ({model_params_b:g}B 4-bit base + LoRA adapters/activations ≈ {total:.0f} GB VRAM)."
        else:
            total = max(16.0, weights_gb * 1.45 + 6.0)
            note = f"LoRA fine-tuning ({model_params_b:g}B {prec.upper()} weights + adapters/activations ≈ {total:.0f} GB VRAM)."
    else:
        # Inference: model weights + ~25% KV cache & CUDA runtime headroom
        total = max(8.0, weights_gb * 1.25 + 2.0)
        note = f"Inference serving ({model_params_b:g}B {prec.upper()} weights + ~25% KV-cache/CUDA headroom ≈ {total:.0f} GB VRAM)."
    return round(total, 1), note


def _representative_region(geo_constraint: str) -> str:
    return {
        "EU": "europe-west4",
        "US": "us-central1",
        "APAC": "asia-northeast1",
        "GLOBAL": "us-central1",
    }.get((geo_constraint or "GLOBAL").upper(), "us-central1")


def recommend_gpu_architecture(
    workload_type: str = "inference",
    model_params_b: float = 70.0,
    precision: str = "bf16",
    max_hourly_usd: Optional[float] = None,
    duration_hours: int = 24,
    geo_constraint: str = "GLOBAL",
    sla_priority: str = "balanced",
    include_tpus: bool = True,
    min_ram_gb: Optional[int] = None,
) -> dict[str, Any]:
    """
    Principal GCP AI & Enterprise Compute sizing & procurement advisor.
    Evaluates NVIDIA GPUs (B200/H200/H100/A100/L4/T4), Cloud TPUs (v6e Trillium, v5e, v5p),
    and Large CPU/Memory shapes (C4/C3/M3/N4) using live Cloud Billing SKU pricing
    (Accelerator + vCPU + RAM) and recommends the optimal consumption strategy.
    """
    wl = (workload_type or "inference").strip().lower()
    is_cpu_workload = wl in ("cpu_memory", "analytics", "sap", "ray_head", "etl", "cpu")
    req_vram_gb, vram_note = (
        (float(min_ram_gb or 512), f"High-memory/CPU workload targeting >= {int(min_ram_gb or 512)} GB RAM.")
        if is_cpu_workload
        else _estimate_required_vram_gb(workload_type, float(model_params_b), precision)
    )
    sla = (sla_priority or "balanced").strip().lower()
    dur = max(1, int(duration_hours or 24))
    rep_region = _representative_region(geo_constraint)

    # Determine recommended GCP consumption strategy
    if sla in ("production", "high_sla", "strict"):
        recommended_model = "ON_DEMAND" if dur < 168 else "RESERVATION"
        strategy_rationale = (
            "Strict SLA / production serving cannot tolerate Spot preemptions. "
            "Use On-Demand or an immediate/Calendar Mode Reservation for guaranteed availability."
        )
    elif wl in ("full_training", "pretraining", "training", "lora", "qlora", "fine_tuning", "finetuning"):
        if dur >= 48:
            recommended_model = "DWS_FLEX_START"
            strategy_rationale = (
                "Multi-day training/fine-tuning on scarce GPUs/TPUs works best with DWS Flex-Start (up to 7-day non-preemptible runs "
                "at discounted pricing) or Calendar Mode reservations, with Spot + checkpointing as an opportunistic fallback."
            )
        else:
            recommended_model = "SPOT"
            strategy_rationale = (
                "Short checkpointed training/fine-tuning jobs save ~60-70% with Spot VMs/TPUs; fall back to DWS Flex-Start if Spot obtainability is low."
            )
    else:
        if sla in ("cost", "cheapest", "dev", "batch"):
            recommended_model = "SPOT"
            strategy_rationale = "Cost-optimized/dev/batch workloads save ~60-70% on Spot VMs/TPUs."
        else:
            recommended_model = "ANY"
            strategy_rationale = "Balanced priority: compare On-Demand, Spot, and DWS Flex-Start across zones and pick the best score/cost."

    candidates: list[dict[str, Any]] = []
    for slug, spec in GPU_CATALOG.items():
        if is_cpu_workload:
            if spec.resource_category != "CPU_MEM":
                continue
            raw_units = max(1, math.ceil(req_vram_gb / max(1, spec.vram_gb)))
            if raw_units > 8:
                continue
        else:
            if spec.resource_category == "CPU_MEM":
                continue
            if spec.resource_category == "TPU" and not include_tpus:
                continue
            raw_units = max(1, math.ceil(req_vram_gb / max(1, spec.vram_gb)))
            max_allowed = 64 if spec.resource_category == "TPU" else 16
            if raw_units > max_allowed:
                continue
            if slug == "nvidia-tesla-t4" and (wl in ("full_training", "pretraining", "training") or model_params_b > 13):
                continue

        shape = resolve_machine_shape(spec, raw_units)
        od_cost = estimate_hourly_cost(spec, shape, region=rep_region, consumption_model="ON_DEMAND")
        spot_cost = estimate_hourly_cost(spec, shape, region=rep_region, consumption_model="SPOT")
        flex_cost = estimate_hourly_cost(spec, shape, region=rep_region, consumption_model="DWS_FLEX_START")

        od_hourly = od_cost["total_hourly_usd"]
        spot_hourly = spot_cost["total_hourly_usd"]
        flex_hourly = flex_cost["total_hourly_usd"]
        effective_hourly = (
            spot_hourly
            if recommended_model == "SPOT"
            else (flex_hourly if recommended_model == "DWS_FLEX_START" else od_hourly)
        )
        within_budget = True if max_hourly_usd is None else (spot_hourly <= float(max_hourly_usd))
        od_within_budget = True if max_hourly_usd is None else (od_hourly <= float(max_hourly_usd))

        single_node_bonus = 20 if shape.vm_count == 1 else 0
        budget_bonus = 35 if within_budget else -40
        vram_waste_ratio = (shape.total_gpus * spec.vram_gb) / max(1.0, req_vram_gb)
        efficiency_bonus = max(0, int(25 - (vram_waste_ratio - 1.0) * 8))
        cost_penalty = min(40, int(effective_hourly * 0.45))
        fit_score = max(1, min(100, 50 + single_node_bonus + budget_bonus + efficiency_bonus - cost_penalty))

        notes: list[str] = []
        if shape.sizing_note:
            notes.append(shape.sizing_note)
        if spec.resource_category == "TPU":
            notes.append(
                f"Cloud TPU topology {shape.tpu_topology or shape.machine_type} (JAX/PyTorch-XLA/vLLM-TPU; host CPU/RAM bundled in chip SKU)."
            )
        elif spec.resource_category == "CPU_MEM":
            notes.append(f"Total compute: {od_cost['vcpus_total']} vCPUs + {od_cost['ram_gb_total']} GB RAM.")
        else:
            notes.append(
                f"True VM cost includes host {od_cost['vcpus_total']} vCPUs + {od_cost['ram_gb_total']} GB RAM "
                f"(On-Demand: ${od_cost['accelerator_hourly_usd']}/hr GPU + ${od_cost['vcpu_hourly_usd']}/hr vCPU + ${od_cost['ram_hourly_usd']}/hr RAM)."
            )
        if max_hourly_usd is not None and not od_within_budget and within_budget:
            notes.append(
                f"Fits ${max_hourly_usd:g}/hr budget on Spot (${spot_hourly}/hr) or DWS Flex-Start (~${flex_hourly}/hr), not On-Demand (${od_hourly}/hr)."
            )
        elif max_hourly_usd is not None and not within_budget:
            notes.append(
                f"Exceeds ${max_hourly_usd:g}/hr budget even on Spot (${spot_hourly}/hr) — consider INT4/FP8 quantization or TPU v5e/v6e."
            )
        if spec.supports_calendar_mode:
            notes.append("Supports GCP Calendar Mode (1-90 day guaranteed future reservations) & DWS Flex-Start.")

        candidates.append(
            {
                "gpu_type": spec.slug,
                "resource_category": spec.resource_category,
                "display_name": spec.display_name,
                "gpu_count": shape.total_gpus,
                "vm_count": shape.vm_count,
                "machine_type": shape.machine_type,
                "tpu_topology": shape.tpu_topology,
                "total_vram_gb": shape.total_gpus * spec.vram_gb,
                "vcpus_total": od_cost["vcpus_total"],
                "ram_gb_total": od_cost["ram_gb_total"],
                "est_ondemand_hourly_usd": od_hourly,
                "est_spot_hourly_usd": spot_hourly,
                "est_dws_flex_hourly_usd": flex_hourly,
                "est_cud_1yr_hourly_usd": od_cost["cud_1yr_hourly_usd"],
                "est_cud_3yr_hourly_usd": od_cost["cud_3yr_hourly_usd"],
                "cost_breakdown_ondemand": od_cost,
                "cost_breakdown_spot": spot_cost,
                "cost_breakdown_dws_flex": flex_cost,
                "pricing_source": od_cost["pricing_source"],
                "est_total_run_usd_spot": round(spot_hourly * dur, 2),
                "est_total_run_usd_ondemand": round(od_hourly * dur, 2),
                "within_budget_spot": within_budget,
                "within_budget_ondemand": od_within_budget,
                "supports_calendar_mode": spec.supports_calendar_mode,
                "fit_score": fit_score,
                "notes": notes,
            }
        )

    candidates.sort(key=lambda c: (-int(c["within_budget_spot"]), -c["fit_score"], c["est_spot_hourly_usd"]))
    top = candidates[:5]

    next_actions: list[str] = []
    if top:
        best = top[0]
        next_actions.append(
            f"Run live hunt: hunt_gpu_capacity(gpu_type='{best['gpu_type']}', gpu_count={best['gpu_count']}, "
            f"consumption_model='{recommended_model}', geo_constraint='{geo_constraint}')"
        )
        if best["supports_calendar_mode"]:
            next_actions.append(
                f"If live stock is tight, run check_future_capacity(gpu_type='{best['gpu_type']}', gpu_count={best['gpu_count']}, geo_constraint='{geo_constraint}')"
            )
        next_actions.append(
            f"If stocked out today, launch a $0 7-day watch: start_background_hunt(gpu_type='{best['gpu_type']}', gpu_count={best['gpu_count']}, action_mode='NOTIFY_AND_PROPOSE', geo_constraint='{geo_constraint}')"
        )

    return {
        "workload_summary": {
            "workload_type": wl,
            "model_params_b": model_params_b,
            "precision": precision.upper(),
            "duration_hours": dur,
            "max_hourly_usd": max_hourly_usd,
            "geo_constraint": geo_constraint,
            "representative_region": rep_region,
            "estimated_vram_gb": req_vram_gb,
            "vram_explanation": vram_note,
        },
        "recommended_consumption_model": recommended_model,
        "strategy_rationale": strategy_rationale,
        "recommendations": top,
        "next_actions": next_actions,
    }


def diagnose_capacity_blockers(
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    project_id: str = "",
    geo_constraint: str = "GLOBAL",
    error_message: str = "",
    quota_od_free: Optional[float] = None,
    quota_spot_free: Optional[float] = None,
) -> dict[str, Any]:
    """
    Diagnoses GPU deployment blockers (Quota=0 vs. ZONE_RESOURCE_POOL_EXHAUSTED stockouts) and outputs
    exact GCP quota metric names, direct GCP Console quota-increase URLs, fallback GPU families,
    and recommended next actions (DWS Flex-Start, Calendar Mode, or 7-day background hunt).
    """
    spec: GPUSpec | None = GPU_CATALOG.get(gpu_type)
    if not spec:
        raise ValueError(f"Unknown gpu_type '{gpu_type}'. Supported: {', '.join(GPU_CATALOG.keys())}")
    resolved_project = (project_id or "").strip() or detect_default_gcp_project() or "<YOUR_PROJECT_ID>"
    shape = resolve_machine_shape(spec, max(1, int(gpu_count or 1)))
    err_upper = (error_message or "").upper()

    is_quota_issue = (
        "QUOTA" in err_upper
        or (quota_od_free is not None and quota_od_free < shape.total_gpus and (quota_spot_free is None or quota_spot_free < shape.total_gpus))
    )
    is_stockout = (
        "ZONE_RESOURCE_POOL_EXHAUSTED" in err_upper
        or "STOCKOUT" in err_upper
        or "EXHAUSTED" in err_upper
        or "DOES NOT HAVE ENOUGH RESOURCES" in err_upper
    )

    if is_quota_issue:
        blocker_type = "QUOTA_EXHAUSTED"
        summary = (
            f"Project '{resolved_project}' lacks sufficient quota for {shape.total_gpus}x {spec.display_name}. "
            "No zone failover can bypass regional quota=0 — you must either request a quota increase or pivot to a fallback GPU/region."
        )
    elif is_stockout:
        blocker_type = "ZONE_STOCKOUT"
        summary = (
            f"Compute Engine hit physical stockout (ZONE_RESOURCE_POOL_EXHAUSTED) for {shape.total_gpus}x {spec.display_name}. "
            "Pivot to another scored zone/region, switch to DWS Flex-Start or Calendar Mode, or start a 7-day autonomous hunt."
        )
    else:
        blocker_type = "CAPACITY_TRIAGE"
        summary = (
            f"Triage playbook for {shape.total_gpus}x {spec.display_name} ({shape.vm_count}x {shape.machine_type}) "
            f"in project '{resolved_project}' ({geo_constraint})."
        )

    quotas_url = (
        f"https://console.cloud.google.com/iam-admin/quotas?project={resolved_project}"
        f"&metric={spec.od_quota_metric}"
    )
    spot_quotas_url = (
        f"https://console.cloud.google.com/iam-admin/quotas?project={resolved_project}"
        f"&metric={spec.spot_quota_metric}"
    )

    fallback_details = []
    for fb_slug in spec.fallbacks:
        fb = GPU_CATALOG.get(fb_slug)
        if not fb:
            continue
        fb_shape = resolve_machine_shape(fb, shape.total_gpus)
        fallback_details.append(
            {
                "gpu_type": fb.slug,
                "display_name": fb.display_name,
                "machine_type": fb_shape.machine_type,
                "vm_count": fb_shape.vm_count,
                "est_ondemand_hourly_usd": round(fb.hourly_ondemand_usd * fb_shape.total_gpus, 2),
                "est_spot_hourly_usd": round(fb.hourly_spot_usd * fb_shape.total_gpus, 2),
                "od_quota_metric": fb.od_quota_metric,
            }
        )

    action_plan = [
        f"Option 1 (Immediate Pivot): Call hunt_gpu_capacity(gpu_type='{spec.slug}', gpu_count={shape.total_gpus}, allow_fallback=True, geo_constraint='{geo_constraint}') to find open zones or available fallback GPUs.",
        f"Option 2 (7-Day Autonomous Watch, $0): Call start_background_hunt(gpu_type='{spec.slug}', gpu_count={shape.total_gpus}, action_mode='NOTIFY_AND_PROPOSE', geo_constraint='{geo_constraint}', duration_days=7) so Cloud Scheduler watches every 5 minutes and notifies you.",
    ]
    if spec.supports_calendar_mode:
        action_plan.append(
            f"Option 3 (Guaranteed Future Window): Call check_future_capacity(gpu_type='{spec.slug}', gpu_count={shape.total_gpus}, geo_constraint='{geo_constraint}') to check GCP Calendar Mode / DWS Flex-Start windows."
        )
    if is_quota_issue or blocker_type == "CAPACITY_TRIAGE":
        action_plan.append(
            f"Option 4 (Quota Increase): Request {shape.total_gpus} units of `{spec.od_quota_metric}` (or `{spec.spot_quota_metric}` for Spot) at {quotas_url}"
        )

    return {
        "blocker_type": blocker_type,
        "summary": summary,
        "project_id": resolved_project,
        "requested_shape": {
            "gpu_type": spec.slug,
            "display_name": spec.display_name,
            "machine_type": shape.machine_type,
            "vm_count": shape.vm_count,
            "total_gpus": shape.total_gpus,
        },
        "quota_metrics": {
            "on_demand_metric": spec.od_quota_metric,
            "spot_metric": spec.spot_quota_metric,
            "console_od_quota_url": quotas_url,
            "console_spot_quota_url": spot_quotas_url,
        },
        "fallback_gpus": fallback_details,
        "action_plan": action_plan,
    }


def hunt_gpu_capacity(
    project_id: str = "",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: str = "ANY",
    geo_constraint: str = "GLOBAL",
    allow_fallback: bool = True,
    gcs_bucket_region: Optional[str] = None,
    include_capacity_advice: bool = True,
    project_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    Runs a live GPU / Cloud TPU / Large CPU capacity hunt across one or multiple GCP projects,
    checking regional quotas, live TPU Cloud Quotas, idle/shared reservations, 48h stockouts,
    Spot Capacity Advisor, and live Cloud Billing SKU pricing (Accelerator + vCPU + RAM + 1yr/3yr CUD).
    """
    client = CloudAgentClient()
    if client.is_connected:
        res = client.request(
            "POST",
            "/api/hunt",
            json_body={
                "project_id": project_id,
                "project_ids": project_ids or [],
                "gpu_type": gpu_type,
                "gpu_count": gpu_count,
                "consumption_model": consumption_model,
                "geo_constraint": geo_constraint,
                "allow_fallback": allow_fallback,
                "gcs_bucket_region": gcs_bucket_region,
                "include_capacity_advice": include_capacity_advice,
            },
        )
        return res.get("result", res)

    resolved = _resolve_project(project_id)
    if run_gpu_hunt is None:
        return {
            "cloud_agent_required": True,
            "mode": "local_adc_missing_deps",
            "message": (
                "Local GCP Python SDK (`google-cloud-compute`) is not installed in this Python env. "
                "Connect your deployed Capacity Hunter v2 Cloud Agent via `connect_cloud_agent(base_url, owner_email, access_code)` "
                "(works immediately with zero local pip dependencies!) or run `./install_antigravity_plugin.sh` with internet access."
            ),
        }
    out = run_gpu_hunt(
        project_id=resolved,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        consumption_model=consumption_model,  # type: ignore[arg-type]
        geo_constraint=geo_constraint,  # type: ignore[arg-type]
        allow_fallback=allow_fallback,
        gcs_bucket_region=gcs_bucket_region,
        include_capacity_advice=include_capacity_advice,
    )
    out["execution_mode"] = "local_adc"
    return out


def check_future_capacity(
    project_id: str = "",
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    region: Optional[str] = None,
    geo_constraint: str = "GLOBAL",
    min_duration_days: int = 1,
    max_duration_days: int = 7,
    start_window_days: int = 30,
) -> dict[str, Any]:
    """
    Probes GCP Compute Engine Calendar Mode (advice.calendarMode) for 1-90 day future GPU reservation windows.
    Works via your connected Cloud Agent OR local_adc mode.
    """
    client = CloudAgentClient()
    if client.is_connected:
        res = client.request(
            "POST",
            "/api/calendar-check",
            json_body={
                "project_id": project_id,
                "gpu_type": gpu_type,
                "gpu_count": gpu_count,
                "region": region,
                "geo_constraint": geo_constraint,
                "min_duration_days": min_duration_days,
                "max_duration_days": max_duration_days,
                "start_window_days": start_window_days,
            },
        )
        return res.get("result", res)

    resolved = _resolve_project(project_id)
    if run_calendar_mode_check is None:
        return {
            "cloud_agent_required": True,
            "mode": "local_adc_missing_deps",
            "message": (
                "Local GCP Python SDK is not installed in this Python env. "
                "Connect your Cloud Agent via `connect_cloud_agent(...)` to run Calendar Mode checks immediately."
            ),
        }
    out = run_calendar_mode_check(
        project_id=resolved,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        region=region,
        geo_constraint=geo_constraint,
        min_duration_days=min_duration_days,
        max_duration_days=max_duration_days,
        start_window_days=start_window_days,
    )
    out["execution_mode"] = "local_adc"
    return out


def start_background_hunt(
    gpu_type: str = "nvidia-h100-80gb",
    gpu_count: int = 8,
    consumption_model: str = "ANY",
    geo_constraint: str = "GLOBAL",
    duration_days: int = 7,
    poll_interval_minutes: int = 5,
    action_mode: str = "NOTIFY_AND_PROPOSE",
    resource_kind: str = "VM_INSTANCE",
    max_hourly_usd: Optional[float] = None,
    min_spot_obtainability: float = 0.4,
    preferred_zones: Optional[list[str]] = None,
    allow_fallback: bool = True,
    check_calendar_mode: bool = True,
    confirm_auto_provision: bool = False,
    project_id: str = "",
    project_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Starts a 1-30 day autonomous background GPU/TPU hunt on your connected Capacity Hunter v2 Cloud Agent."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("start_background_hunt")
    res = client.request(
        "POST",
        "/api/missions",
        json_body={
            "project_id": project_id,
            "project_ids": project_ids or [],
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "consumption_model": consumption_model,
            "geo_constraint": geo_constraint,
            "preferred_zones": preferred_zones or [],
            "allow_fallback": allow_fallback,
            "action_mode": action_mode,
            "resource_kind": resource_kind,
            "max_hourly_usd": max_hourly_usd,
            "min_spot_obtainability": min_spot_obtainability,
            "duration_days": duration_days,
            "poll_interval_minutes": poll_interval_minutes,
            "check_calendar_mode": check_calendar_mode,
            "confirm_auto_provision": confirm_auto_provision,
        },
    )
    return res.get("result", res)


def list_background_hunts() -> dict[str, Any]:
    """Lists your active and past 7-day background GPU hunting missions and unread alerts."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("list_background_hunts")
    return client.request("GET", "/api/missions")


def get_background_hunt_details(mission_id: str) -> dict[str, Any]:
    """Gets full details, recent audit events, and linked proposal for a specific background hunt mission."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("get_background_hunt_details")
    return client.request("GET", f"/api/missions/{mission_id}")


def run_background_hunt_now(mission_id: str) -> dict[str, Any]:
    """Immediately runs one evaluation cycle for an active background hunt mission without waiting for the 5-min schedule."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("run_background_hunt_now")
    return client.request("POST", f"/api/missions/{mission_id}/run-now")


def analyze_mission_with_ai(mission_id: str, notify_channels: bool = False) -> dict[str, Any]:
    """Runs Vertex AI (Gemini Flash) escalation analysis on a background hunt mission to diagnose blockers & suggest GPU/TPU pivots."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("analyze_mission_with_ai")
    res = client.request(
        "POST",
        f"/api/missions/{mission_id}/ai-advise",
        json_body={"notify_channels": notify_channels},
    )
    return res.get("result", res)


def update_background_hunt(
    mission_id: str,
    action: str,
) -> dict[str, Any]:
    """Pauses, resumes, or cancels one of your background GPU hunting missions."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("update_background_hunt")
    res = client.request("POST", f"/api/missions/{mission_id}/action", json_body={"action": action.upper()})
    return res.get("result", res)


def propose_gpu_provisioning(
    zone: str,
    gpu_type: str,
    gpu_count: int = 1,
    provisioning_model: str = "DWS_FLEX_START",
    resource_kind: str = "VM_INSTANCE",
    cluster_name: str = "ai-cluster",
    project_id: str = "",
) -> dict[str, Any]:
    """Creates a locked $0 AWAITING_APPROVAL provisioning proposal on your connected Cloud Agent."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("propose_gpu_provisioning")
    res = client.request(
        "POST",
        "/api/proposals",
        json_body={
            "project_id": project_id,
            "zone": zone,
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "provisioning_model": provisioning_model,
            "resource_kind": resource_kind,
            "cluster_name": cluster_name,
        },
    )
    return res.get("result", res)


def list_my_requests() -> dict[str, Any]:
    """Lists your pending $0 proposals and live provisioned GPU resources."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("list_my_requests")
    return client.request("GET", "/api/requests")


def configure_chat_webhook(
    webhook_url: str = "",
    channel: str = "auto",
    webhook_secret: str = "",
    send_test: bool = True,
) -> dict[str, Any]:
    """Connects (or disconnects) a Slack, Google Chat, Microsoft Teams, or HMAC-signed Custom Webhook."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("configure_chat_webhook")
    res = client.request(
        "POST",
        "/api/notifications/google-chat",
        json_body={
            "webhook_url": webhook_url,
            "channel": channel,
            "webhook_secret": webhook_secret,
            "send_test": send_test,
        },
    )
    return res.get("result", res)


def get_enterprise_governance_status() -> dict[str, Any]:
    """Returns effective RBAC role, org FinOps burn vs cap, 4-eyes policy, target projects, provisioning profile, and Vertex AI cost."""
    client = CloudAgentClient()
    if not client.is_connected:
        return _not_connected_payload("get_enterprise_governance_status")
    res = client.request("GET", "/api/governance/status")
    return res.get("result", res)


# ---------------------------------------------------------------------------
# Pure Python Stdlib MCP JSON-RPC 2.0 Stdio Server
# ---------------------------------------------------------------------------

GPU_ENUM = list(GPU_CATALOG.keys())

TOOL_REGISTRY: list[dict[str, Any]] = [
    {
        "name": "get_plugin_status",
        "description": "Returns Capacity Hunter status: active mode (cloud_connected vs local_adc), default GCP project, and available capabilities.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": get_plugin_status,
    },
    {
        "name": "connect_cloud_agent",
        "description": "Connects Antigravity Chat & Side-Pane to your deployed Capacity Hunter v2 Cloud Run / API Gateway server.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "base_url": {"type": "string", "description": "Deployed Capacity Hunter v2 Web/Gateway URL (https://...)"},
                "owner_email": {"type": "string", "description": "Authorized user email"},
                "access_code": {"type": "string", "description": "Connector Access Code / passcode"},
                "auth_type": {"type": "string", "enum": ["passcode", "oauth_sso", "iam"], "default": "passcode"},
                "project_id": {"type": "string", "description": "Optional default GCP project ID"},
            },
            "required": ["base_url"],
        },
        "handler": connect_cloud_agent,
    },
    {
        "name": "recommend_gpu_architecture",
        "description": (
            "Principal GCP AI Infrastructure sizing & cost advisor (works instantly offline). "
            "Computes VRAM/KV-cache fit, recommends GPU shapes (B200/H200/H100/A100/L4/T4), compares On-Demand/Spot/DWS Flex-Start costs, "
            "and returns an actionable procurement plan."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workload_type": {
                    "type": "string",
                    "enum": ["inference", "lora", "qlora", "fine_tuning", "full_training", "cpu_memory", "analytics", "sap", "ray_head"],
                    "default": "inference",
                },
                "model_params_b": {"type": "number", "description": "Model parameter count in billions (e.g., 7, 8, 32, 70, 405)", "default": 70.0},
                "precision": {"type": "string", "enum": ["bf16", "fp16", "fp8", "int8", "int4", "fp32"], "default": "bf16"},
                "max_hourly_usd": {"type": "number", "description": "Optional hourly USD budget cap"},
                "duration_hours": {"type": "integer", "description": "Expected run duration in hours", "default": 24},
                "geo_constraint": {"type": "string", "enum": ["EU", "US", "APAC", "GLOBAL"], "default": "GLOBAL"},
                "sla_priority": {"type": "string", "enum": ["cost", "balanced", "production"], "default": "balanced"},
                "include_tpus": {"type": "boolean", "description": "Include Cloud TPUs (v6e Trillium, v5e, v5p) alongside NVIDIA GPUs", "default": True},
                "min_ram_gb": {"type": "integer", "description": "Target RAM (GB) for cpu_memory / analytics / sap workloads"},
            },
        },
        "handler": recommend_gpu_architecture,
    },
    {
        "name": "diagnose_capacity_blockers",
        "description": (
            "Diagnoses GPU quota=0 vs ZONE_RESOURCE_POOL_EXHAUSTED stockouts and returns exact GCP quota metric names, "
            "direct GCP Console quota-increase URLs, fallback GPU families, and a step-by-step recovery plan."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "gpu_type": {"type": "string", "enum": GPU_ENUM, "default": "nvidia-h100-80gb"},
                "gpu_count": {"type": "integer", "default": 8},
                "project_id": {"type": "string", "default": ""},
                "geo_constraint": {"type": "string", "enum": ["EU", "US", "APAC", "GLOBAL"], "default": "GLOBAL"},
                "error_message": {"type": "string", "description": "Optional GCP error message (e.g., ZONE_RESOURCE_POOL_EXHAUSTED or QUOTA_EXCEEDED)", "default": ""},
                "quota_od_free": {"type": "number", "description": "Optional observed On-Demand free quota"},
                "quota_spot_free": {"type": "number", "description": "Optional observed Spot free quota"},
            },
        },
        "handler": diagnose_capacity_blockers,
    },
    {
        "name": "hunt_gpu_capacity",
        "description": (
            "Runs a live GCP GPU capacity hunt across zones, checking regional On-Demand & Spot quotas, "
            "idle reservations, 48h stockout logs, and Spot Capacity Advisor obtainability scores."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "default": ""},
                "project_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional list of GCP project IDs for parallel multi-project hunting (or ['ALL'] for all configured org projects)"},
                "gpu_type": {"type": "string", "enum": GPU_ENUM, "default": "nvidia-h100-80gb"},
                "gpu_count": {"type": "integer", "default": 8},
                "consumption_model": {"type": "string", "enum": ["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"], "default": "ANY"},
                "geo_constraint": {"type": "string", "enum": ["EU", "US", "APAC", "GLOBAL"], "default": "GLOBAL"},
                "allow_fallback": {"type": "boolean", "default": True},
                "gcs_bucket_region": {"type": "string"},
                "include_capacity_advice": {"type": "boolean", "default": True},
            },
        },
        "handler": hunt_gpu_capacity,
    },
    {
        "name": "check_future_capacity",
        "description": "Probes GCP Compute Engine Calendar Mode (advice.calendarMode) for 1-90 day guaranteed future GPU reservation windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "default": ""},
                "gpu_type": {"type": "string", "enum": GPU_ENUM, "default": "nvidia-h100-80gb"},
                "gpu_count": {"type": "integer", "default": 8},
                "region": {"type": "string"},
                "geo_constraint": {"type": "string", "enum": ["EU", "US", "APAC", "GLOBAL"], "default": "GLOBAL"},
                "min_duration_days": {"type": "integer", "default": 1},
                "max_duration_days": {"type": "integer", "default": 7},
                "start_window_days": {"type": "integer", "default": 30},
            },
        },
        "handler": check_future_capacity,
    },
    {
        "name": "start_background_hunt",
        "description": (
            "Starts a 1-30 day autonomous background GPU/TPU hunt on your Cloud Run + Cloud Scheduler v2 agent. "
            "Defaults to safe $0 NOTIFY_AND_PROPOSE mode."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "gpu_type": {"type": "string", "enum": GPU_ENUM, "default": "nvidia-h100-80gb"},
                "gpu_count": {"type": "integer", "default": 8},
                "consumption_model": {"type": "string", "enum": ["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"], "default": "ANY"},
                "geo_constraint": {"type": "string", "enum": ["EU", "US", "APAC", "GLOBAL"], "default": "GLOBAL"},
                "duration_days": {"type": "integer", "default": 7},
                "poll_interval_minutes": {"type": "integer", "default": 5},
                "action_mode": {"type": "string", "enum": ["NOTIFY_ONLY", "NOTIFY_AND_PROPOSE", "AUTO_PROVISION"], "default": "NOTIFY_AND_PROPOSE"},
                "resource_kind": {"type": "string", "enum": ["VM_INSTANCE", "RESERVATION", "TPU_QUEUED_RESOURCE", "GKE_NODE_POOL", "FUTURE_RESERVATION"], "default": "VM_INSTANCE"},
                "max_hourly_usd": {"type": "number"},
                "min_spot_obtainability": {"type": "number", "default": 0.4},
                "preferred_zones": {"type": "array", "items": {"type": "string"}},
                "allow_fallback": {"type": "boolean", "default": True},
                "check_calendar_mode": {"type": "boolean", "default": True},
                "confirm_auto_provision": {"type": "boolean", "default": False},
                "project_id": {"type": "string", "default": ""},
                "project_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional list of GCP project IDs for parallel multi-project background hunting (or ['ALL'])"},
            },
        },
        "handler": start_background_hunt,
    },
    {
        "name": "list_background_hunts",
        "description": "Lists your active and past 7-day autonomous background GPU hunting missions and unread alerts.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": list_background_hunts,
    },
    {
        "name": "get_background_hunt_details",
        "description": "Gets full mission state, audit events, and linked proposal for a specific background hunt.",
        "inputSchema": {
            "type": "object",
            "properties": {"mission_id": {"type": "string"}},
            "required": ["mission_id"],
        },
        "handler": get_background_hunt_details,
    },
    {
        "name": "run_background_hunt_now",
        "description": "Immediately triggers one evaluation cycle for an active background hunt mission.",
        "inputSchema": {
            "type": "object",
            "properties": {"mission_id": {"type": "string"}},
            "required": ["mission_id"],
        },
        "handler": run_background_hunt_now,
    },
    {
        "name": "analyze_mission_with_ai",
        "description": (
            "Runs Vertex AI (Gemini Flash) escalation analysis on a background hunt mission, diagnosing quota=0 vs stockout walls "
            "and recommending concrete GPU/Cloud TPU/CPU pivots with live hourly pricing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "notify_channels": {"type": "boolean", "default": False, "description": "Also push the AI pivot card to Slack/Google Chat/Email"},
            },
            "required": ["mission_id"],
        },
        "handler": analyze_mission_with_ai,
    },
    {
        "name": "update_background_hunt",
        "description": "Pauses, resumes, or cancels one of your background GPU hunting missions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "action": {"type": "string", "enum": ["PAUSE", "RESUME", "CANCEL"]},
            },
            "required": ["mission_id", "action"],
        },
        "handler": update_background_hunt,
    },
    {
        "name": "propose_gpu_provisioning",
        "description": "Creates a locked $0 AWAITING_APPROVAL provisioning proposal (VM, Reservation, TPU, GKE Node Pool, or Future Reservation).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "gpu_type": {"type": "string", "enum": GPU_ENUM},
                "gpu_count": {"type": "integer", "default": 1},
                "provisioning_model": {"type": "string", "enum": ["ON_DEMAND", "SPOT", "DWS_FLEX_START"], "default": "DWS_FLEX_START"},
                "resource_kind": {"type": "string", "enum": ["VM_INSTANCE", "RESERVATION", "TPU_QUEUED_RESOURCE", "GKE_NODE_POOL", "FUTURE_RESERVATION"], "default": "VM_INSTANCE"},
                "cluster_name": {"type": "string", "default": "ai-cluster"},
                "project_id": {"type": "string", "default": ""},
            },
            "required": ["zone", "gpu_type"],
        },
        "handler": propose_gpu_provisioning,
    },
    {
        "name": "list_my_requests",
        "description": "Lists your pending $0 proposals and live provisioned GPU resources.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": list_my_requests,
    },
    {
        "name": "configure_chat_webhook",
        "description": "Connects (or disconnects) a Slack, Google Chat, Microsoft Teams, or HMAC-SHA256 Custom Webhook for background alerts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "webhook_url": {"type": "string", "default": ""},
                "channel": {"type": "string", "enum": ["auto", "slack", "google_chat", "teams", "custom_webhook"], "default": "auto"},
                "webhook_secret": {"type": "string", "default": ""},
                "send_test": {"type": "boolean", "default": True},
            },
        },
        "handler": configure_chat_webhook,
    },
    {
        "name": "get_enterprise_governance_status",
        "description": "Returns your RBAC role, org FinOps hourly burn vs cap, 4-eyes peer approval threshold, configured multi-project targets, provisioning profile, and Vertex AI self-cost.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": get_enterprise_governance_status,
    },
]

_TOOL_MAP: dict[str, Callable[..., Any]] = {entry["name"]: entry["handler"] for entry in TOOL_REGISTRY}

_TOOL_UI_META: dict[str, dict[str, Any]] = {
    "recommend_gpu_architecture": SCORECARD_TOOL_META,
    "hunt_gpu_capacity": SCORECARD_TOOL_META,
    "diagnose_capacity_blockers": SCORECARD_TOOL_META,
    "list_background_hunts": MISSIONS_PANE_TOOL_META,
    "list_my_requests": MISSIONS_TOOL_META,
    "analyze_mission_with_ai": MISSIONS_TOOL_META,
}


def handle_jsonrpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Processes a single MCP JSON-RPC 2.0 message and returns a response dict (or None for notifications)."""
    method = str(msg.get("method") or "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no 'id' and must not emit a response
    if req_id is None and method.startswith("notifications/"):
        return None

    if method == "initialize":
        proto = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                },
                "serverInfo": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        tools = []
        for t in TOOL_REGISTRY:
            item: dict[str, Any] = {
                "name": t["name"],
                "description": t["description"],
                "inputSchema": t["inputSchema"],
            }
            if t["name"] in _TOOL_UI_META:
                item["_meta"] = _TOOL_UI_META[t["name"]]
            tools.append(item)
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    if method == "resources/list":
        resources = [
            {
                "uri": res["uri"],
                "name": res["name"],
                "description": res["description"],
                "mimeType": res["mimeType"],
                "_meta": res["meta"],
            }
            for res in MCP_APP_RESOURCES.values()
        ]
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}}

    if method == "resources/read":
        uri = str(params.get("uri") or "")
        entry = MCP_APP_RESOURCES.get(uri)
        if not entry:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": f"Resource not found: {uri}"},
            }
        html = entry["builder"]()
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "contents": [
                    {
                        "uri": entry["uri"],
                        "mimeType": entry["mimeType"],
                        "text": html,
                        "_meta": entry["meta"],
                    }
                ]
            },
        }

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        fn = _TOOL_MAP.get(tool_name)
        if fn is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
            }
        try:
            result = fn(**arguments)
            call_res: dict[str, Any] = {
                "content": [{"type": "text", "text": json.dumps(result, indent=2, default=str)}],
                "isError": False,
            }
            if isinstance(result, dict):
                call_res["structuredContent"] = result
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": call_res,
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, indent=2)}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_stdio_message(stdin: Any) -> tuple[dict[str, Any] | None, bool]:
    """
    Reads one JSON-RPC message from stdin.
    Supports both newline-delimited JSON (MCP standard) and Content-Length framed messages.
    Returns (message_dict_or_None, used_content_length_framing).
    """
    while True:
        line = stdin.readline()
        if not line:
            return None, False
        if isinstance(line, bytes):
            text = line.decode("utf-8", errors="replace").strip()
        else:
            text = line.strip()
        if not text:
            continue
        if text.lower().startswith("content-length:"):
            length = int(text.split(":", 1)[1].strip())
            # Consume remaining headers until blank line
            while True:
                hdr = stdin.readline()
                if not hdr:
                    return None, True
                hdr_str = hdr.decode("utf-8", errors="replace") if isinstance(hdr, bytes) else hdr
                if not hdr_str.strip():
                    break
            body = stdin.read(length)
            body_str = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
            return json.loads(body_str), True
        return json.loads(text), False


def _write_stdio_message(stdout: Any, payload: dict[str, Any], use_content_length: bool) -> None:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stdout.write(header + encoded)
    else:
        stdout.write(encoded + b"\n")
    stdout.flush()


def main() -> None:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            msg, framed = _read_stdio_message(stdin)
        except Exception as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_stdio_message(stdout, err, False)
            continue
        if msg is None:
            break
        resp = handle_jsonrpc_message(msg)
        if resp is not None:
            _write_stdio_message(stdout, resp, framed)


if __name__ == "__main__":
    main()
