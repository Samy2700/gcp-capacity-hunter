# Capacity Hunter v2

**Capacity Hunter** is a self-hosted autonomous GPU hunting agent, MCP server, and Web Dashboard deployed **100% inside your own GCP project**. It lets **Claude** (`claude.ai`, Desktop, Chromebook, and Mobile) inspect real-time GCP GPU availability, quotas, Spot obtainability, and future reservation windows—or **launch 1–30 day autonomous background hunts** (powered by Cloud Scheduler + Firestore) that continuously watch capacity, auto-propose or budget-capped auto-reserve with zone failover, and notify you by email when capacity appears.

---

## How It Works (Details)

* **Supported GPUs (`8` families):** `B200` (`a4-highgpu-8g`), `H200` (`a3-ultragpu-8g`), `H100 Mega` (`a3-megagpu-8g`), `H100` (`a3-highgpu`), `A100 80GB/40GB` (`a2-ultragpu/highgpu`), `L4` (`g2-standard`), and `T4` (`n1-standard`).
* **Live Read-Only Signals (`6` probes):** Regional On-Demand & Spot quotas (`compute.regions.list`), zone hardware catalog (`acceleratorTypes`), idle paid reservations (`reservations`), 48-hour `ZONE_RESOURCE_POOL_EXHAUSTED` stockout logs (`logging.entries.list`), **Spot Capacity Advisor** obtainability scores (`advice/capacity`), and **Calendar Mode** 1–90 day reservation windows (`advice/calendarMode`).
* **Autonomous Background Agent & Approval-Gated Workflow (`15` MCP tools + Web Dashboard):**
  * **Tab 1 — My Proposals & Approvals:** Review pending `$0` proposals, inspect audit history and locked Compute Engine payloads, **Accept** / **Decline** (with reason), **Sync GCP** operation status (also auto-synced every 5 minutes), or **Teardown GCP & Delete** live resources.
  * **Tab 2 — GPU Capacity Hunt:** Run live capacity hunts directly in the browser, check Calendar Mode, save proposals, or jump straight into a 7-day background hunt.
  * **Tab 3 — Background Hunts & Email Alerts (v2):** Start 1–30 day autonomous background missions (`NOTIFY_AND_PROPOSE` `$0` default, `NOTIFY_ONLY`, or opt-in budget-capped `AUTO_PROVISION` with automatic zone failover on stockout), run immediate checks, pause/resume/cancel, inspect event timelines, and test email notifications (SMTP, Resend, or SendGrid + Firestore outbox).
  * **Tab 4 — Authorized Users (`Admin Only`):** Deployers/admins can add, rotate, or revoke teammate emails in one click from the Web Dashboard (persisted in Firestore `app_config/authorized_users`). Even without `--sso`, each added teammate automatically gets a unique, one-time personal access code stored only as a salted PBKDF2-SHA256 hash so users cannot impersonate one another.
  * **MCP Tools:** `hunt_gpu_capacity`, `check_future_capacity`, `list_recent_hunts`, `propose_gpu_provisioning` (`$0`), `list_my_requests`, `approve_gpu_request`, `decline_gpu_request`, `delete_gpu_request`, plus v2 background agent tools: `start_background_hunt`, `list_background_hunts`, `get_background_hunt_details`, `update_background_hunt`, `run_background_hunt_now`, `list_my_alerts`, and `send_test_email_alert`. *(No `project_id` needed in prompts — defaults to your deployed project.)*

---

## Step-by-Step Installation

### Step 1: Prerequisites & GCP Authentication

Choose **Google Cloud Shell** (easiest, zero local setup) or your own **local/external terminal**:

* **Target GCP Project requirements:** Billing must be enabled, and your Google account needs permissions to enable APIs and create service accounts, IAM bindings, Cloud Run, Firestore, Secret Manager, and API Gateway (typically `Owner`, or `Editor` + `Security Admin`).
* **Option A — Google Cloud Shell (Recommended):** Open [shell.cloud.google.com](https://shell.cloud.google.com/?show=terminal). `git`, `gcloud`, `terraform`, and `python3` are pre-installed and already signed in.
* **Option B — External / Local Terminal:**
  1. Install `git`, `python3`, `terraform` ($\ge$ `1.5`), and the [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install). *(Docker is optional — if absent or unable to push, the installer builds remotely inside your project via Cloud Build.)*
  2. Authenticate `gcloud` to your Google account and set your default project:
     ```bash
     gcloud auth login
     gcloud config set project YOUR_PROJECT_ID
     ```

### Step 2: Deploy into Your GCP Project

```bash
git clone https://github.com/Samy2700/gcp-capacity-hunter.git
cd gcp-capacity-hunter
./deploy.sh
```

1. Answer the **4 interactive prompts** (`↑`/`↓` arrows + `Enter`):
   1. **Target GCP Project**
   2. **GCP Region**
   3. **Authorized user email(s)** *(select your account, enter comma-separated team emails, or pass `--users "alice@co.com,bob@co.com"`)*
   4. **Live VM/Reservation provisioning? (`y/N`)** — press `Enter` for **Strict Read-Only** (`$0` compute spend risk), or `y` to enable approval-gated VM/Reservation creation.
2. **Pre-Flight Consent Gate:** Review the exact GCP APIs, IAM roles, and resources printed on screen, then type **`y`** to deploy (~5–10 minutes on first API Gateway creation).
3. **Save your output:** Copy the printed **Remote MCP URL** (`https://capacity-hunter-gw-....gateway.dev/mcp`), **Web Dashboard URL**, and **Connector Access Code** *(stored in Secret Manager)*.
   * *Forgot them later? Run `./deploy.sh --show-info` in Cloud Shell anytime.*

> **Using Corporate OIDC SSO (`--sso`) instead of an Access Code?** Run `./deploy.sh --sso`, enter your OAuth Client ID & Secret + allowed domain(s), then add the printed **OIDC Redirect URI** (`https://<gateway-url>/oauth/idp/callback`) to your OAuth Client's authorized redirect URIs.

### Step 3: Connect to Claude

1. Open [claude.ai/settings/connectors](https://claude.ai/settings/connectors) *(or Claude Desktop → **Settings → Connectors**)* → **Add custom connector**.
2. Set **Name:** `Capacity Hunter` and **Remote MCP Server URL:** `https://<your-gateway-url>/mcp` *(leave OAuth Client ID/Secret blank)*.
3. Click **Add**, then click **Connect**.
4. In the sign-in popup, enter your **authorized email** + **Connector Access Code** *(or click **Sign in with Google** in `--sso` mode)* and approve.

---

## Example Prompts (Claude)

* *"Find where I can get 8x H100 GPUs in Europe with good Spot obtainability and check my quota."*
* *"Look for 4x L4 GPUs in the US and compare On-Demand vs. Spot options."*
* *"No immediate H100 stock—check Calendar Mode for a 7-day reservation window starting in the next 30 days."*
* *"Propose 1x L4 VM in the best European zone (do not approve it yet)."*
* *"Show my pending GPU proposals and their current status."*
* *"Turn in the background for 7 days hunting for 8x H100 GPUs in Europe, create a $0 proposal as soon as Spot or Calendar Mode opens, and email me."*
* *"Start a 7-day background hunt for 1x L4 in Europe with AUTO_PROVISION capped at $1.00/hr and email me once it is provisioned."*
* *"Check the status and alerts of my running background hunts."*

---

## Security, Flags & Cost

* **Default Security (`14` APIs):** IAM-private Cloud Run (`invoker_iam_disabled = false`, zero `allUsers`), fronted by GCP API Gateway (`x-google-allow: configured`), private Cloud Scheduler OIDC invoker (`gpu-hunter-scheduler-sa` -> `/internal/worker/tick`, never exposed via API Gateway), OAuth 2.1 + PKCE (`S256`) + DCR/CIMD, secrets in Secret Manager (`roles/secretmanager.secretAccessor` per secret), and an isolated `gcp-capacity-hunter` Firestore Native DB.
* **Default SA Roles:** `roles/compute.viewer`, `roles/logging.viewer`, `roles/datastore.user` (`+ instanceAdmin.v1` & `futureReservationUser` only if Live Provisioning is enabled).
* **Common Flags:** `--project <ID>`, `--region <REG>`, `--read-only` / `--live-provisioning`, `--users "a@co.com,b@co.com"`, `--email-setup`, `--smtp-host <HOST>`, `--resend-api-key <KEY>`, `--sendgrid-api-key <KEY>`, `--show-info`, `--rotate-code`, `--sso`, `--web-ui-approval-only`, `--step-by-step`.
* **Cost & Teardown:** Cloud Run scales to zero (`$0` idle compute); Cloud Scheduler includes 3 free jobs/mo (`$0.10/job/mo` after); Secret Manager is `~$0.12/mo`; background engine uses `$0` LLM tokens; compute spend is **`$0`** unless Live Provisioning is enabled **and** you approve a proposal (or explicitly confirm a budget-capped `AUTO_PROVISION` mission). Run `./destroy.sh` in Cloud Shell to remove all created GCP resources.

## Disclaimer
Copyright 2026 Google LLC. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.
