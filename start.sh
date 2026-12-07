#!/usr/bin/env bash
set -euo pipefail

# Single-process server: serves Web UI (/), REST API (/api/*), and MCP Server (/mcp)
exec uvicorn gpu_hunter_mcp.web_app:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"
