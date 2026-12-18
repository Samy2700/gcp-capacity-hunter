"""
Capacity Hunter Antigravity AuxPane UI Sidecar Server (Zero-Dependency Python 3 Stdlib).

Binds strictly to 127.0.0.1:${ANTIGRAVITY_SIDECAR_WEB_PORT:-8787}, validates
X-Sidecar-Token on all POST / /_sidecar/* requests, serves the theme-adaptive
AuxPane UI, runs instant local ADC GPU hunts (Mode 1 when google-cloud-compute
is available), and proxies 7-day background missions + approvals to the user's
deployed Cloud Run v2 server (Mode 2) using pure Python stdlib (zero pip deps!).
"""

from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

UI_DIR = Path(__file__).parent / "ui"
INDEX_HTML = (UI_DIR / "index.html").read_text(encoding="utf-8")
STYLES_CSS = (UI_DIR / "styles.css").read_text(encoding="utf-8")
PRELOAD_JS = (UI_DIR / "preload.js").read_text(encoding="utf-8")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def _config_path() -> Path:
    override = os.getenv("CAPACITY_HUNTER_CONFIG_DIR", "").strip()
    if override:
        return Path(override) / "cloud_connection.json"
    return Path.home() / ".config" / "capacity-hunter" / "cloud_connection.json"


def _legacy_config_paths() -> list[Path]:
    paths: list[Path] = []
    for env_key in ("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "PLUGIN_DATA"):
        val = os.getenv(env_key, "").strip()
        if val:
            paths.append(Path(val) / "cloud_connection.json")
    return paths


def load_cloud_config() -> dict[str, Any]:
    path = _config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("base_url"):
                return data
        except Exception:
            pass
    if not os.getenv("CAPACITY_HUNTER_CONFIG_DIR", "").strip():
        for legacy in _legacy_config_paths():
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
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return cfg


def clear_cloud_config() -> None:
    path = _config_path()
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


class StdlibCloudClient:
    """Zero-dependency HTTP client for Capacity Hunter v2 Cloud Run / API Gateway."""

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

    def _login_with_passcode(self) -> str:
        if not (self.owner_email and self.access_code):
            raise RuntimeError("Missing owner_email or access_code for passcode authentication.")
        jar = CookieJar()
        opener = build_opener(HTTPCookieProcessor(jar), _NoRedirect())
        with opener.open(Request(f"{self.base_url}/login", method="GET"), timeout=20) as resp:
            html_body = resp.read().decode("utf-8", errors="replace")
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_body)
        csrf_token = m.group(1) if m else ""
        form = urlencode({
            "email": self.owner_email,
            "passcode": self.access_code,
            "csrf_token": csrf_token,
        }).encode("utf-8")
        post_req = Request(
            f"{self.base_url}/login",
            data=form,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with opener.open(post_req, timeout=20):
                pass
        except HTTPError as exc:
            if exc.code not in (302, 303):
                if exc.code == 401:
                    raise RuntimeError(
                        "Sign-in rejected (HTTP 401 — Connector Access Code invalid or rotated). "
                        "Reconnect in Tab 2 with your latest Access Code (or run ./deploy.sh --show-info)."
                    ) from exc
                raise RuntimeError(f"Login failed (HTTP {exc.code}).") from exc

        cookie_val = ""
        for c in jar:
            if c.name == "gpu_hunter_session":
                cookie_val = c.value
                break
        if not cookie_val:
            raise RuntimeError("Sign-in rejected. Check your authorized email and Connector Access Code.")
        self.session_cookie = cookie_val
        updated = dict(self.cfg)
        updated["session_cookie"] = cookie_val
        save_cloud_config(updated)
        return cookie_val

    def request(self, method: str, path: str, *, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.is_connected:
            raise RuntimeError("Cloud Agent is not connected.")

        if self.auth_type == "passcode" and not self.session_cookie:
            self._login_with_passcode()

        for attempt in (1, 2):
            headers: dict[str, str] = {"Accept": "application/json"}
            if self.auth_type == "iam":
                headers["Authorization"] = f"Bearer {_get_gcloud_id_token(self.base_url)}"
            elif self.auth_type == "oauth_sso" and self.oauth_access_token:
                headers["Authorization"] = f"Bearer {self.oauth_access_token}"
            elif self.session_cookie:
                headers["Cookie"] = f"gpu_hunter_session={self.session_cookie}"

            body_bytes: bytes | None = None
            if json_body is not None:
                body_bytes = json.dumps(json_body).encode("utf-8")
                headers["Content-Type"] = "application/json"

            req = Request(f"{self.base_url}{path}", data=body_bytes, method=method.upper(), headers=headers)
            try:
                with build_opener().open(req, timeout=90) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw) if raw.strip() else {}
                    return parsed if isinstance(parsed, dict) else {"data": parsed}
            except HTTPError as exc:
                err_raw = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401 and self.auth_type == "passcode" and attempt == 1:
                    self._login_with_passcode()
                    continue
                if exc.code == 401 and self.auth_type == "oauth_sso" and attempt == 1 and self.oauth_refresh_token and self.oauth_client_id:
                    form = urlencode(
                        {
                            "grant_type": "refresh_token",
                            "refresh_token": self.oauth_refresh_token,
                            "client_id": self.oauth_client_id,
                        }
                    ).encode("utf-8")
                    tok_req = Request(
                        f"{self.base_url}/oauth/token",
                        data=form,
                        method="POST",
                        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                    )
                    with build_opener().open(tok_req, timeout=20) as resp:
                        toks = json.loads(resp.read().decode("utf-8"))
                    self.oauth_access_token = str(toks.get("access_token") or "")
                    self.oauth_refresh_token = str(toks.get("refresh_token") or self.oauth_refresh_token)
                    updated = dict(self.cfg)
                    updated["oauth_access_token"] = self.oauth_access_token
                    updated["oauth_refresh_token"] = self.oauth_refresh_token
                    save_cloud_config(updated)
                    continue
                try:
                    err_json = json.loads(err_raw)
                    detail = err_json.get("detail") or err_json.get("error") or err_raw[:300]
                except Exception:
                    detail = err_raw[:300]
                raise RuntimeError(f"Cloud Agent HTTP {exc.code}: {detail}") from exc

        raise RuntimeError("Cloud Agent authentication failed.")


def _send_agent_message(conversation_id: str, message: str) -> dict[str, Any]:
    """Invokes Antigravity's agentapi CLI cleanly (no shell=True) to post into the active chat."""
    if not message.strip():
        raise ValueError("Message cannot be empty.")
    exe = os.getenv("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    args = ["send-message", conversation_id, message] if conversation_id else ["new-conversation", message]
    cmd = [exe, "agentapi", *args] if exe else ["agentapi", *args]
    out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=20).strip()
    if not out:
        return {"ok": True}
    try:
        return json.loads(out)
    except Exception:
        return {"ok": True, "output": out}


def handle_api_post(path: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Pure request dispatcher (unit-testable without binding a socket)."""
    if path == "/_sidecar/send-message":
        conv_id = str(data.get("conversationId") or os.getenv("ANTIGRAVITY_CONVERSATION_ID", "")).strip()
        msg = str(data.get("message") or "")
        return 200, _send_agent_message(conv_id, msg)

    if path == "/api/status":
        cfg = load_cloud_config()
        connected = bool(cfg.get("base_url"))
        server_info: dict[str, Any] = {}
        if connected:
            try:
                server_info = StdlibCloudClient(cfg).request("GET", "/api/me")
            except Exception as exc:
                server_info = {"warning": str(exc)}
        return 200, {
            "mode": "cloud_connected" if connected else "local_adc",
            "default_project": detect_default_gcp_project(),
            "cloud": {
                "connected": connected,
                "base_url": cfg.get("base_url", ""),
                "auth_type": cfg.get("auth_type", "passcode"),
                "owner_email": cfg.get("owner_email", ""),
                "server_info": server_info,
            },
        }

    if path == "/api/cloud/connect":
        clean_url = _validate_base_url(str(data.get("base_url") or ""))
        cfg = {
            "base_url": clean_url,
            "auth_type": str(data.get("auth_type") or "passcode").strip().lower(),
            "owner_email": str(data.get("owner_email") or "").strip().lower(),
            "access_code": str(data.get("access_code") or "").strip(),
            "project_id": str(data.get("project_id") or "").strip(),
            "session_cookie": "",
        }
        client = StdlibCloudClient(cfg)
        me = client.request("GET", "/api/me")
        if me.get("default_project") and not cfg["project_id"]:
            cfg["project_id"] = str(me["default_project"])
        if me.get("email") and not cfg["owner_email"]:
            cfg["owner_email"] = str(me["email"])
        cfg["session_cookie"] = client.session_cookie
        save_cloud_config(cfg)
        return 200, {"connected": True, "base_url": clean_url, "server_info": me}

    if path == "/api/cloud/disconnect":
        clear_cloud_config()
        return 200, {"disconnected": True, "mode": "local_adc"}

    if path == "/api/hunt":
        client = StdlibCloudClient()
        payload = {
            "project_id": str(data.get("project_id") or ""),
            "gpu_type": str(data.get("gpu_type") or "nvidia-h100-80gb"),
            "gpu_count": int(data.get("gpu_count") or 8),
            "consumption_model": str(data.get("consumption_model") or "ANY"),
            "geo_constraint": str(data.get("geo_constraint") or "GLOBAL"),
            "allow_fallback": bool(data.get("allow_fallback", True)),
            "include_capacity_advice": bool(data.get("include_capacity_advice", True)),
        }
        if client.is_connected:
            res = client.request("POST", "/api/hunt", json_body=payload)
            return 200, {"result": res.get("result", res), "mode": "cloud_connected"}
        proj = payload["project_id"].strip() or detect_default_gcp_project()
        if not proj:
            return 400, {"error": "Enter a GCP Project ID or connect your Cloud Agent in Tab 2."}
        try:
            from gpu_hunter_mcp.gcp_collector import run_gpu_hunt
        except ImportError as exc:
            return 400, {
                "error": (
                    f"Local ADC dependencies ({exc.name}) are not installed in this Python env. "
                    "Connect your deployed Cloud Agent in Tab 2 (works with zero local deps!) "
                    "or run `./install_antigravity_plugin.sh` to create the plugin venv."
                )
            }
        result = run_gpu_hunt(
            project_id=proj,
            gpu_type=payload["gpu_type"],
            gpu_count=payload["gpu_count"],
            consumption_model=payload["consumption_model"],  # type: ignore[arg-type]
            geo_constraint=payload["geo_constraint"],  # type: ignore[arg-type]
            allow_fallback=payload["allow_fallback"],
            include_capacity_advice=payload["include_capacity_advice"],
        )
        return 200, {"result": result, "mode": "local_adc"}

    if path == "/api/calendar":
        client = StdlibCloudClient()
        payload = {
            "project_id": str(data.get("project_id") or ""),
            "gpu_type": str(data.get("gpu_type") or "nvidia-h100-80gb"),
            "gpu_count": int(data.get("gpu_count") or 8),
            "region": data.get("region") or None,
            "geo_constraint": str(data.get("geo_constraint") or "GLOBAL"),
        }
        if client.is_connected:
            res = client.request("POST", "/api/calendar-check", json_body=payload)
            return 200, {"result": res.get("result", res)}
        proj = payload["project_id"].strip() or detect_default_gcp_project()
        if not proj:
            return 400, {"error": "Enter a GCP Project ID or connect your Cloud Agent in Tab 2."}
        from gpu_hunter_mcp.gcp_collector import run_calendar_mode_check
        result = run_calendar_mode_check(
            project_id=proj,
            gpu_type=payload["gpu_type"],
            gpu_count=payload["gpu_count"],
            region=payload["region"],
            geo_constraint=payload["geo_constraint"],
        )
        return 200, {"result": result}

    # Mode 2 (Cloud Agent required) routes
    client = StdlibCloudClient()
    if not client.is_connected:
        return 400, {
            "error": "Connect your 7-Day Cloud Agent first (Tab 2 -> Connect or Deploy).",
            "cloud_agent_required": True,
        }

    if path == "/api/missions/list":
        return 200, client.request("GET", "/api/missions")
    if path == "/api/missions/start":
        return 200, client.request("POST", "/api/missions", json_body=data)
    if path == "/api/missions/action":
        mid = str(data.get("mission_id") or "").strip()
        action = str(data.get("action") or "").upper()
        return 200, client.request("POST", f"/api/missions/{mid}/action", json_body={"action": action})
    if path == "/api/missions/run-now":
        mid = str(data.get("mission_id") or "").strip()
        return 200, client.request("POST", f"/api/missions/{mid}/run-now")
    if path == "/api/missions/delete":
        mid = str(data.get("mission_id") or "").strip()
        return 200, client.request("DELETE", f"/api/missions/{mid}")
    if path == "/api/notifications/webhook":
        return 200, client.request("POST", "/api/notifications/google-chat", json_body=data)
    if path == "/api/notifications/test":
        return 200, client.request("POST", "/api/alerts/test-google-chat")
    if path == "/api/requests/list":
        return 200, client.request("GET", "/api/requests")
    if path == "/api/requests/propose":
        return 200, client.request("POST", "/api/proposals", json_body=data)
    if path == "/api/requests/approve":
        rid = str(data.get("request_id") or "").strip()
        return 200, client.request("POST", f"/api/requests/{rid}/approve")
    if path == "/api/requests/decline":
        rid = str(data.get("request_id") or "").strip()
        return 200, client.request(
            "POST",
            f"/api/requests/{rid}/decline",
            json_body={"reason": str(data.get("reason") or "")},
        )
    if path == "/api/requests/delete":
        rid = str(data.get("request_id") or "").strip()
        return 200, client.request("DELETE", f"/api/requests/{rid}")

    return 404, {"error": f"Unknown API endpoint: {path}"}


class SidecarRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        print(f"[capacity-hunter-sidecar] {format % args}", flush=True)

    def _validate_token(self, parsed_url: Any) -> bool:
        expected = os.getenv("ANTIGRAVITY_SIDECAR_UI_TOKEN", "").strip()
        if not expected:
            return True
        provided = self.headers.get("X-Sidecar-Token", "").strip()
        if not provided:
            qs = parse_qs(parsed_url.query)
            provided = (qs.get("token") or [""])[0].strip()
        return bool(provided) and hmac.compare_digest(provided, expected)

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send_bytes(200, "text/html; charset=utf-8", INDEX_HTML.encode("utf-8"))
            return
        if parsed.path == "/styles.css":
            self._send_bytes(200, "text/css; charset=utf-8", STYLES_CSS.encode("utf-8"))
            return
        if parsed.path == "/preload.js":
            self._send_bytes(200, "application/javascript; charset=utf-8", PRELOAD_JS.encode("utf-8"))
            return
        if parsed.path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._validate_token(parsed):
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                data = {}
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON body: {exc}"})
            return

        try:
            status, payload = handle_api_post(parsed.path, data)
            self._send_json(status, payload)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})


def main() -> None:
    port = int(os.getenv("ANTIGRAVITY_SIDECAR_WEB_PORT", "8787") or "8787")
    server = ThreadingHTTPServer(("127.0.0.1", port), SidecarRequestHandler)
    print(f"[capacity-hunter-sidecar] listening on 127.0.0.1:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
