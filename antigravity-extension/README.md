# Capacity Hunter — Google Antigravity & VS Code Extension

Official zero-dependency extension (`.vsix`) for **Google Antigravity** and **VS Code** connecting directly to your self-hosted **Capacity Hunter v2** enterprise GCP server.

## Features
- **Sidebar Icon & Native Side Panel:** View and manage 7-day autonomous GPU/TPU hunts, `$0` proposals, live Cloud Quotas, 1yr/3yr CUD pricing, and Vertex AI Gemini pivot advisories right inside Antigravity.
- **Encrypted Keychain Auth:** Supports both **Corporate SSO (OAuth 2.1 PKCE)** and **Connector Access Code** stored in VS Code / Antigravity `SecretStorage`.
- **1-Click Remote MCP Registration:** Automatically registers `https://<your-gateway>/mcp` (`streamable-http`) in Antigravity's `mcp_config.json` so Chat immediately gets all 22 MCP tools — zero Python, Docker, or `gcloud` on developer laptops.
- **Enterprise Governance:** Displays your RBAC role (`VIEWER` / `REQUESTER` / `APPROVER` / `ADMIN`), 4-eyes approval rules, org-wide hourly FinOps burn cap, Shared VPC / No-External-IP profile, and Vertex AI self-cost telemetry.

## Install from `.vsix`
1. Open **Google Antigravity** (or VS Code) -> **Extensions** (`Ctrl+Shift+X` / `Cmd+Shift+X`).
2. Click `...` (top right) -> **Install from VSIX...** -> choose `capacity-hunter-2.0.0.vsix`.
3. Click the **Capacity Hunter** radar icon in the Activity Bar and enter your deployed Gateway URL.
