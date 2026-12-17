import json
import os
from pathlib import Path
import subprocess
import sys

from gpu_hunter_mcp.mcp_apps import (
    MCP_APP_MIME_TYPE,
    MISSIONS_APP_URI,
    SCORECARD_APP_URI,
    build_missions_app_html,
    build_scorecard_app_html,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "antigravity-plugin"


def test_external_antigravity_plugin_packaging_is_shippable() -> None:
    plugin = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "capacity-hunter"
    assert plugin["displayName"] == "Capacity Hunter"
    assert plugin["category"] == "deployment"
    assert len(plugin["keywords"]) >= 5
    assert plugin["repository"].startswith("https://github.com/")
    assert (PLUGIN_ROOT / "README.md").exists()
    assert (PLUGIN_ROOT / "agents" / "capacity-advisor.md").exists()
    assert (PLUGIN_ROOT / "skills" / "capacity-hunter" / "SKILL.md").exists()

    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Google Antigravity" in readme
    assert "Claude" in readme
    assert "MCP Apps" in readme
    assert "--auto-connect" in readme

    agent_md = (PLUGIN_ROOT / "agents" / "capacity-advisor.md").read_text(encoding="utf-8")
    assert "Deploy Cloud Agent via Chat" in agent_md
    assert "--auto-connect" in agent_md

    deploy_sh = (REPO_ROOT / "deploy.sh").read_text(encoding="utf-8")
    assert "--auto-connect" in deploy_sh
    assert "cloud_connection.json" in deploy_sh


def test_mcp_app_html_is_csp_safe_and_sep1865_compliant() -> None:
    for html in (build_scorecard_app_html(), build_missions_app_html()):
        assert len(html) < 200_000
        assert "ui/initialize" in html
        assert "ui/notifications/initialized" in html
        assert "ui/notifications/tool-result" in html
        assert "ui/notifications/host-context-changed" in html
        assert "ui/notifications/size-changed" in html
        assert "ui/resource-teardown" in html
        assert "ui/message" in html
        assert "tools/call" in html
        assert "--color-background-primary" in html
        assert "--color-text-primary" in html
        # Strict default CSP: zero external CDN script/stylesheet links
        assert '<script src="http' not in html.lower()
        assert '<link rel="stylesheet" href="http' not in html.lower()


def test_stdio_mcp_exposes_mcp_app_resources_meta_and_structured_content(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["CAPACITY_HUNTER_CONFIG_DIR"] = str(tmp_path)
    env["CAPACITY_HUNTER_DISABLE_LIVE_PRICING"] = "1"

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": SCORECARD_APP_URI}},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": MISSIONS_APP_URI}},
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "recommend_gpu_architecture",
                "arguments": {"workload_type": "lora", "model_params_b": 70, "precision": "bf16", "geo_constraint": "EU"},
            },
        },
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "gpu_hunter_mcp.local_mcp"],
        input="".join(json.dumps(r) + "\n" for r in reqs),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert len(lines) == 6

    # 1. Capabilities include resources
    assert "resources" in lines[0]["result"]["capabilities"]

    # 2. tools/list has _meta.ui.resourceUri and aux_pane entrypoint
    tools_by_name = {t["name"]: t for t in lines[1]["result"]["tools"]}
    assert tools_by_name["recommend_gpu_architecture"]["_meta"]["ui"]["resourceUri"] == SCORECARD_APP_URI
    assert tools_by_name["hunt_gpu_capacity"]["_meta"]["ui"]["resourceUri"] == SCORECARD_APP_URI
    assert tools_by_name["diagnose_capacity_blockers"]["_meta"]["ui"]["resourceUri"] == SCORECARD_APP_URI
    assert tools_by_name["list_background_hunts"]["_meta"]["ui"]["resourceUri"] == MISSIONS_APP_URI
    assert tools_by_name["list_background_hunts"]["_meta"]["com.google.antigravity/ui"]["entrypoints"][0]["type"] == "aux_pane"
    assert tools_by_name["analyze_mission_with_ai"]["_meta"]["ui"]["resourceUri"] == MISSIONS_APP_URI

    # 3. resources/list exposes both MCP Apps
    res_by_uri = {r["uri"]: r for r in lines[2]["result"]["resources"]}
    assert res_by_uri[SCORECARD_APP_URI]["mimeType"] == MCP_APP_MIME_TYPE
    assert res_by_uri[MISSIONS_APP_URI]["mimeType"] == MCP_APP_MIME_TYPE

    # 4. resources/read returns valid MCP App HTML documents
    sc_content = lines[3]["result"]["contents"][0]
    assert sc_content["mimeType"] == MCP_APP_MIME_TYPE
    assert "Capacity Hunter Scorecard" in sc_content["text"]

    ms_content = lines[4]["result"]["contents"][0]
    assert ms_content["mimeType"] == MCP_APP_MIME_TYPE
    assert "Capacity Hunter Missions" in ms_content["text"]

    # 5. tools/call returns BOTH content and structuredContent
    call_res = lines[5]["result"]
    assert call_res["isError"] is False
    assert isinstance(call_res["structuredContent"], dict)
    assert len(call_res["structuredContent"]["recommendations"]) >= 1
