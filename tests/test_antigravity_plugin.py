import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from gpu_hunter_mcp import local_mcp

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "antigravity-plugin"
SIDECAR_DIR = PLUGIN_ROOT / "sidecars" / "capacity_hunter_ui"


def _load_sidecar_module() -> Any:
    spec = importlib.util.spec_from_file_location("capacity_hunter_sidecar_server", SIDECAR_DIR / "server.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plugin_manifests_agent_and_theme_css_tokens() -> None:
    plugin = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "capacity-hunter"
    assert plugin["logo"] == "assets/logo.svg"
    assert (PLUGIN_ROOT / plugin["logo"]).exists()
    assert 1 <= len(plugin["suggestedPrompts"]) <= 3

    mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    assert "capacity-hunter" in mcp_cfg["mcpServers"]

    sidecar = json.loads((SIDECAR_DIR / "sidecar.json").read_text(encoding="utf-8"))
    assert sidecar["has_web_ui"] is True
    assert sidecar["restart_policy"] == "always"
    views = sidecar["ui_config"]["views"]
    assert views[0]["entrypoint"] == "SIDECAR_UI_ENTRYPOINT_AUX_PANE"
    assert views[0]["show_in_toolbar"] is True
    assert "${HOME}/.config/capacity-hunter" in sidecar["sandbox"]["read_write_paths"]

    css = (SIDECAR_DIR / "ui" / "styles.css").read_text(encoding="utf-8")
    assert "--background" in css
    assert "--foreground" in css
    assert "--primary" in css
    assert "--card" in css
    assert "--vscode-" not in css

    skill = (PLUGIN_ROOT / "skills" / "capacity-hunter" / "SKILL.md").read_text(encoding="utf-8")
    assert "name: capacity-hunter" in skill
    assert "Workspace IaC Patching" in skill
    assert "recommend_gpu_architecture" in skill

    agent_md = (PLUGIN_ROOT / "agents" / "capacity-advisor.md").read_text(encoding="utf-8")
    assert "name: capacity-advisor" in agent_md
    assert "mainAgent: true" in agent_md
    assert "subagent: true" in agent_md
    assert "inheritMcp: true" in agent_md
    assert "# Capacity Advisor Persona" in agent_md


def test_advisor_brain_tools_sizing_and_blocker_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "enterprise-ai-prod")

    # 70B LoRA fine-tuning for 72h under $40/hr -> recommends DWS_FLEX_START and valid machine shapes
    rec = local_mcp.recommend_gpu_architecture(
        workload_type="lora",
        model_params_b=70.0,
        precision="bf16",
        max_hourly_usd=40.0,
        duration_hours=72,
        geo_constraint="EU",
        sla_priority="balanced",
    )
    assert rec["recommended_consumption_model"] == "DWS_FLEX_START"
    assert rec["workload_summary"]["estimated_vram_gb"] > 180
    assert len(rec["recommendations"]) >= 1
    assert any(r["within_budget_spot"] for r in rec["recommendations"])
    assert len(rec["next_actions"]) >= 2

    # Quota=0 diagnosis returns exact GCP quota metric and deep-link Console URL
    diag_q = local_mcp.diagnose_capacity_blockers(
        gpu_type="nvidia-h100-80gb",
        gpu_count=8,
        project_id="enterprise-ai-prod",
        geo_constraint="EU",
        quota_od_free=0,
        quota_spot_free=0,
    )
    assert diag_q["blocker_type"] == "QUOTA_EXHAUSTED"
    assert diag_q["quota_metrics"]["on_demand_metric"] == "NVIDIA_H100_GPUS"
    assert "enterprise-ai-prod" in diag_q["quota_metrics"]["console_od_quota_url"]
    assert len(diag_q["fallback_gpus"]) >= 2

    # Stockout diagnosis classifies ZONE_RESOURCE_POOL_EXHAUSTED accurately
    diag_s = local_mcp.diagnose_capacity_blockers(
        gpu_type="nvidia-h100-80gb",
        gpu_count=8,
        project_id="enterprise-ai-prod",
        error_message="ZONE_RESOURCE_POOL_EXHAUSTED in europe-west4-a",
    )
    assert diag_s["blocker_type"] == "ZONE_STOCKOUT"


def test_hybrid_local_mcp_mode1_and_mode2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-local-proj")

    # Mode 1: local_adc out of the box
    status = local_mcp.get_plugin_status()
    assert status["mode"] == "local_adc"
    assert status["default_project"] == "demo-local-proj"
    assert status["capabilities"]["architecture_and_sizing_advisor"] is True
    assert status["capabilities"]["instant_local_gpu_hunt"] is True
    assert status["capabilities"]["background_7day_hunts"] is False

    # Mode 1 live hunt runs locally via run_gpu_hunt
    monkeypatch.setattr(
        local_mcp,
        "run_gpu_hunt",
        lambda **kw: {"project_id": kw["project_id"], "diagnosis": "Local ADC OK", "top_options": []},
    )
    res = local_mcp.hunt_gpu_capacity(gpu_type="nvidia-l4", gpu_count=1, geo_constraint="EU")
    assert res["execution_mode"] == "local_adc"
    assert res["project_id"] == "demo-local-proj"

    # Mode 2 tool gracefully asks user to connect Cloud Agent when not connected
    bg = local_mcp.start_background_hunt(gpu_type="nvidia-h100-80gb", gpu_count=8)
    assert bg["cloud_agent_required"] is True

    # Simulate connecting to Cloud Agent (Mode 2)
    monkeypatch.setattr(
        local_mcp.CloudAgentClient,
        "request",
        lambda self, method, path, json_body=None: (
            {"email": "alice@co.com", "default_project": "cloud-proj"}
            if path == "/api/me"
            else {"missions": [{"mission_id": "m-1", "status": "ACTIVE"}]}
        ),
    )
    conn = local_mcp.connect_cloud_agent(
        base_url="https://capacity-hunter-gw-test.ew.gateway.dev/mcp",
        owner_email="alice@co.com",
        access_code="secret-code",
    )
    assert conn["connected"] is True
    assert conn["base_url"] == "https://capacity-hunter-gw-test.ew.gateway.dev"

    status2 = local_mcp.get_plugin_status()
    assert status2["mode"] == "cloud_connected"
    assert status2["capabilities"]["background_7day_hunts"] is True

    missions = local_mcp.list_background_hunts()
    assert missions["missions"][0]["mission_id"] == "m-1"


def test_stdlib_mcp_stdio_jsonrpc_handshake_and_tool_call(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["CAPACITY_HUNTER_CONFIG_DIR"] = str(tmp_path)
    env["GOOGLE_CLOUD_PROJECT"] = "stdio-test-proj"

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "recommend_gpu_architecture",
                "arguments": {"workload_type": "inference", "model_params_b": 8, "precision": "bf16"},
            },
        },
    ]
    stdin_payload = "".join(json.dumps(r) + "\n" for r in requests)

    proc = subprocess.run(
        [sys.executable, "-m", "gpu_hunter_mcp.local_mcp"],
        input=stdin_payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert len(lines) == 3  # initialize, tools/list, tools/call (notification emits nothing)
    assert lines[0]["id"] == 1
    assert lines[0]["result"]["serverInfo"]["name"] == "Capacity-Hunter"

    tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
    assert "recommend_gpu_architecture" in tool_names
    assert "diagnose_capacity_blockers" in tool_names
    assert "hunt_gpu_capacity" in tool_names
    assert "start_background_hunt" in tool_names
    assert len(tool_names) >= 14

    call_res = lines[2]["result"]
    assert call_res["isError"] is False
    parsed = json.loads(call_res["content"][0]["text"])
    assert parsed["recommendations"][0]["gpu_type"] in ("nvidia-l4", "nvidia-tesla-t4", "nvidia-tesla-a100", "nvidia-a100-80gb")


def test_sidecar_http_auth_assets_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HUNTER_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sidecar-proj")
    monkeypatch.setenv("ANTIGRAVITY_SIDECAR_UI_TOKEN", "test-sidecar-token-123")

    mod = _load_sidecar_module()
    server = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.SidecarRequestHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # GET assets work without token
        with urlopen(f"http://127.0.0.1:{port}/") as r:
            html = r.read().decode("utf-8")
            assert r.status == 200
            assert "Patch My Repo" in html
            assert "/preload.js" in html

        with urlopen(f"http://127.0.0.1:{port}/preload.js") as r:
            assert r.status == 200
            assert "window.sidecar" in r.read().decode("utf-8")

        # POST without token must be rejected with 401
        req_unauth = Request(f"http://127.0.0.1:{port}/api/status", data=b"{}", method="POST")
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req_unauth)
        assert exc_info.value.code == 401

        # POST with valid X-Sidecar-Token succeeds
        req_auth = Request(
            f"http://127.0.0.1:{port}/api/status",
            data=b"{}",
            method="POST",
            headers={"X-Sidecar-Token": "test-sidecar-token-123", "Content-Type": "application/json"},
        )
        with urlopen(req_auth) as r:
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 200
            assert body["mode"] == "local_adc"
            assert body["default_project"] == "sidecar-proj"
    finally:
        server.shutdown()
        server.server_close()
