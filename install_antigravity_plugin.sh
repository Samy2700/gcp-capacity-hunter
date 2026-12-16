#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${HOME}/.gemini/config/plugins/capacity-hunter"
SKIP_VENV="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target)
      TARGET_DIR="$2"
      shift 2
      ;;
    --skip-venv)
      SKIP_VENV="true"
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install_antigravity_plugin.sh [--target DIR] [--skip-venv]

Installs the Capacity Hunter Antigravity Plugin (Hybrid MCP + Workspace IaC Skill + AuxPane Side-Pane UI)
into ~/.gemini/config/plugins/capacity-hunter.
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1"
      exit 1
      ;;
  esac
done

echo "Installing Capacity Hunter Antigravity Plugin -> ${TARGET_DIR}"
mkdir -p "${TARGET_DIR}"

cp -R "${REPO_ROOT}/antigravity-plugin/." "${TARGET_DIR}/"
rm -rf "${TARGET_DIR}/src"
cp -R "${REPO_ROOT}/src" "${TARGET_DIR}/src"
cp "${REPO_ROOT}/pyproject.toml" "${REPO_ROOT}/README.md" "${TARGET_DIR}/"

chmod +x "${TARGET_DIR}/bin/run_mcp.sh" "${TARGET_DIR}/sidecars/capacity_hunter_ui/run_sidecar.sh"
chmod +x "${REPO_ROOT}/antigravity-plugin/bin/run_mcp.sh" "${REPO_ROOT}/antigravity-plugin/sidecars/capacity_hunter_ui/run_sidecar.sh"

# Resolve ${PLUGIN_ROOT} in installed mcp_config.json to the concrete install directory
python3 - "${TARGET_DIR}/mcp_config.json" "${TARGET_DIR}" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
root = sys.argv[2]
p.write_text(p.read_text(encoding="utf-8").replace("${PLUGIN_ROOT}", root), encoding="utf-8")
PY

if [[ "${SKIP_VENV}" != "true" ]]; then
  if [[ ! -x "${TARGET_DIR}/.venv/bin/python3" ]]; then
    echo "Creating isolated Python venv at ${TARGET_DIR}/.venv..."
    python3 -m venv "${TARGET_DIR}/.venv"
  fi
  echo "Installing gpu-hunter-web-mcp dependencies into plugin venv..."
  "${TARGET_DIR}/.venv/bin/pip" install -q -e "${TARGET_DIR}" || {
    echo "Warning: pip install did not complete (offline/proxy?). Re-run with internet or --skip-venv."
  }
fi

echo ""
echo "========================================================"
echo "  Capacity Hunter Antigravity Plugin Installed!"
echo "========================================================"
echo "  Install Path: ${TARGET_DIR}"
echo "  Next Steps:"
echo "    1. Open Antigravity / Jetski -> Customizations -> Plugins"
echo "    2. Enable 'capacity-hunter' (takes effect live, no restart)"
echo "    3. Click the Capacity Hunter toolbar icon (or ... -> Extensions) to open the Side-Pane!"
echo "========================================================"
