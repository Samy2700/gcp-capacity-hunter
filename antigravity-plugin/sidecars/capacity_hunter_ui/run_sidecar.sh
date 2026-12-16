#!/usr/bin/env bash
set -euo pipefail

SIDECAR_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "${SIDECAR_DIR}/../.." && pwd)"
REPO_ROOT="$(cd "${PLUGIN_DIR}/.." && pwd)"

if [[ -x "${PLUGIN_DIR}/.venv/bin/python3" ]]; then
  PY="${PLUGIN_DIR}/.venv/bin/python3"
elif [[ -x "${REPO_ROOT}/.venv/bin/python3" ]]; then
  PY="${REPO_ROOT}/.venv/bin/python3"
else
  PY="python3"
fi

if [[ -d "${REPO_ROOT}/src" ]]; then
  export PYTHONPATH="${REPO_ROOT}/src:${PYTHONPATH:-}"
elif [[ -d "${PLUGIN_DIR}/src" ]]; then
  export PYTHONPATH="${PLUGIN_DIR}/src:${PYTHONPATH:-}"
fi

exec "${PY}" "${SIDECAR_DIR}/server.py"
