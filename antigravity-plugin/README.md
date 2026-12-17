# Capacity Hunter — Google Antigravity Plugin

**Chat-first Google Cloud Capacity Advisor, Autonomous 7-Day Background Hunter, Workspace IaC Patcher, and Interactive MCP Apps.**

Built for **Google Antigravity** (external & internal) and backed by the **exact same zero-trust Cloud Run v2 backend** as your **Claude Connector** — one enterprise Terraform deployment inside your own GCP project serves both platforms seamlessly.

## What’s Included

- **`capacity-advisor` Custom Agent (`agents/capacity-advisor.md`):** Principal GCP AI & Compute Infrastructure Strategist you can talk to directly in chat for sizing, cost modeling, quota/stockout triage, and IaC patching.
- **`capacity-hunter` Skill (`skills/capacity-hunter/SKILL.md`):** Automatically activates whenever you ask about GPUs, Cloud TPUs, Large CPU/RAM VMs, `ZONE_RESOURCE_POOL_EXHAUSTED` errors, or Terraform/GKE/Ray configs.
- **15 Zero-Dependency MCP Tools (`mcp_config.json`):** Boots on standard Python 3 with zero `pip install` needed:
  - **NVIDIA GPUs:** B200 (180GB), H200 (141GB), H100 Mega (80GB), H100 (80GB), A100 (80GB / 40GB), L4 (24GB), T4 (16GB)
  - **Google Cloud TPUs:** v6e Trillium (`v6e-*`), v5e (`v5litepod-*`), v5p (`v5p-*`)
  - **Large CPU & High-Memory:** `c4-highmem-96`, `c3-highcpu-176`, `m3-ultramem-128`, `m3-megamem-64`, `n4-highmem-80`
  - **Live Cloud Billing SKU Pricing:** True VM hourly cost (`Accelerator + vCPU + RAM = $/hr`) with 6-hour caching and regional fallback.
  - **Vertex AI Gemini Escalations:** 7-day background worker stays `$0` LLM on normal ticks and wakes up Gemini 2.5 Flash on `quota = 0` walls or prolonged stockouts to recommend GPU/TPU/region pivots over Slack, Google Chat, Email, and chat.
- **Open-Standard MCP Apps (`ui://` SEP-1865):** Interactive inline chat cards for live scorecards, `Patch My Repo →`, `$0` proposals, and 7-day mission controls — works natively in external Google Antigravity, Jetski, and Claude.

## Two Zero-Friction Onboarding Paths

### Path A — Deploy via Antigravity Chat (Self-Serve / POC / Dev)
1. Install the **Capacity Hunter** plugin in Google Antigravity (from GitHub `https://github.com/Samy2700/gcp-capacity-hunter`, folder `antigravity-plugin/`, or `./install_antigravity_plugin.sh --skip-venv`).
2. Start using sizing, live Cloud Billing SKU pricing, and blocker diagnostics **immediately (0 seconds)**.
3. When you want **7-day background hunts, Slack/Chat alerts, Vertex AI Gemini pivots, or Claude Connector**, simply say in Antigravity chat:
   > *"Deploy Capacity Hunter into my GCP project `my-project` in `europe-west1`."*
   Antigravity runs `./deploy.sh --yes --auto-connect`, automatically links the plugin (zero copy/paste), and prints your ready-to-paste **Claude Connector URL** (`.../mcp`) too.

### Path B — Enterprise 1-URL Setup (Regulated Orgs)
1. **Platform / Cloud Admin deploys once inside your GCP project** (via CI/CD or Cloud Shell):
   ```bash
   git clone https://github.com/Samy2700/gcp-capacity-hunter.git
   cd gcp-capacity-hunter
   ./deploy.sh
   ```
   Everything runs strictly inside your own GCP perimeter (API Gateway + private Cloud Run + Firestore + Cloud Scheduler + Vertex AI IAM + OAuth 2.1 / Google & Okta SSO).
2. **Engineers install the plugin in Antigravity** (zero IAM / Terraform permissions needed on developer laptops) and connect in 1 chat message:
   > *"Connect Capacity Hunter to `https://<your-gateway>.gateway.dev` with my email and access code."*
