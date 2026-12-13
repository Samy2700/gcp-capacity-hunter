#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: ./connect_claude.sh <CLOUD_RUN_URL>"
  echo "Example: ./connect_claude.sh https://gpu-hunter-web-mcp-xxxx.europe-west1.run.app"
  exit 1
fi

BASE_URL="${1%/}"
MCP_URL="${BASE_URL}/mcp/"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Installing local IAM MCP bridge (gpu-hunter-desktop)..."
if command -v uv >/dev/null 2>&1; then
  CMD="uvx"
  ARGS_JSON="[\"--from\", \"${SCRIPT_DIR}\", \"gpu-hunter-desktop\"]"
else
  python3 -m pip install --user -q -e "${SCRIPT_DIR}"
  BIN_PATH="$(python3 -c 'import shutil; print(shutil.which("gpu-hunter-desktop") or "")')"
  if [[ -z "$BIN_PATH" ]]; then
    BIN_PATH="${HOME}/.local/bin/gpu-hunter-desktop"
  fi
  CMD="${BIN_PATH}"
  ARGS_JSON="[]"
fi

# 1. Detect Claude Desktop config location (macOS or Linux)
if [[ "$(uname -s)" == "Darwin" ]]; then
  CONFIG_FILE="${HOME}/Library/Application Support/Claude/claude_desktop_config.json"
else
  CONFIG_FILE="${HOME}/.config/Claude/claude_desktop_config.json"
fi

python3 - "$CONFIG_FILE" "$CMD" "$ARGS_JSON" "$MCP_URL" <<'PY'
import json, shutil, sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
cmd = sys.argv[2]
args = json.loads(sys.argv[3])
mcp_url = sys.argv[4]

cfg_path.parent.mkdir(parents=True, exist_ok=True)
if cfg_path.exists():
    shutil.copy2(cfg_path, str(cfg_path) + ".bak")
    data = json.loads(cfg_path.read_text(encoding="utf-8") or "{}")
else:
    data = {}

data.setdefault("mcpServers", {})["capacity-hunter"] = {
    "command": cmd,
    "args": args,
    "env": {"CLOUD_RUN_MCP_URL": mcp_url},
}

cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
print(f"Updated Claude Desktop config: {cfg_path}")
PY

# 2. Register with Claude Code CLI if installed
if command -v claude >/dev/null 2>&1; then
  echo "Detected Claude Code CLI — registering MCP server 'capacity-hunter'..."
  claude mcp remove capacity-hunter >/dev/null 2>&1 || true
  claude mcp remove gcp-gpu-hunter >/dev/null 2>&1 || true
  if command -v uv >/dev/null 2>&1; then
    claude mcp add capacity-hunter -e "CLOUD_RUN_MCP_URL=${MCP_URL}" -- uvx --from "${SCRIPT_DIR}" gpu-hunter-desktop
  else
    claude mcp add capacity-hunter -e "CLOUD_RUN_MCP_URL=${MCP_URL}" -- "${CMD}"
  fi
fi

# 3. Register with Gemini CLI if installed (uses same stdio gcloud-IAM bridge)
if command -v gemini >/dev/null 2>&1; then
  echo "Detected Gemini CLI — registering MCP server 'capacity-hunter'..."
  gemini mcp remove capacity-hunter >/dev/null 2>&1 || true
  if command -v uv >/dev/null 2>&1; then
    gemini mcp add --scope user capacity-hunter -e "CLOUD_RUN_MCP_URL=${MCP_URL}" uvx --from "${SCRIPT_DIR}" gpu-hunter-desktop
  else
    gemini mcp add --scope user capacity-hunter -e "CLOUD_RUN_MCP_URL=${MCP_URL}" "${CMD}"
  fi
fi

echo ""
echo "Done!"
echo " - Claude Desktop (macOS/Linux): Restart Claude Desktop and check Connectors/Tools."
echo " - Claude Code CLI: Run 'claude' and type '/mcp' to verify 'capacity-hunter'."
echo " - Gemini CLI: Run 'gemini' and type '/mcp' to verify 'capacity-hunter'."
echo "   (For Remote API Gateway URLs, you can also run: gemini mcp add --transport http capacity-hunter https://<gateway>/mcp)"
echo "(Make sure 'gcloud auth login' is active on this machine.)"
