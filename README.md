# Capacity Hunter

Discover available GCP GPUs, probe regional On-Demand & Spot quotas, query **live GCP Spot Capacity Advisor scores** and **Calendar Mode future reservation windows**, inspect 48-hour stockouts and idle reservations, and manage human-in-the-loop provisioning (`VM_INSTANCE` and `RESERVATION`) — **100% inside your own GCP project**, for **Claude** (`claude.ai`, Desktop, Mobile, Code) and **Gemini CLI**.

---

## 1. Capacity Probing: What Is Checked Live (and GCP Platform Limits)

**Capacity Hunter** supports **8 NVIDIA GPU families** with automatic exact machine-shape sizing (`resolve_machine_shape`) and fallback candidates:
- **NVIDIA B200 (180GB — A4 `a4-highgpu-8g`)**
- **NVIDIA H200 (141GB — A3 Ultra `a3-ultragpu-8g`)**
- **NVIDIA H100 Mega (80GB — A3 Mega `a3-megagpu-8g`)**
- **NVIDIA H100 (80GB — A3 High `a3-highgpu-1g/2g/4g/8g`)**
- **NVIDIA A100 (80GB — A2 Ultra `a2-ultragpu-1g/2g/4g/8g`)**
- **NVIDIA A100 (40GB — A2 High/Mega `a2-highgpu-1g..8g`, `a2-megagpu-16g`)**
- **NVIDIA L4 (24GB — G2 `g2-standard-4/24/48/96`)**
- **NVIDIA T4 (16GB — N1 `n1-standard-4/8/16` + `--accelerator`)**

Every probe runs live, read-only GCP API calls strictly inside your project under existing `compute.googleapis.com` and `logging.googleapis.com`:

| Live Probe Signal | GCP API Call | What It Measures |
| :--- | :--- | :--- |
| **1. Regional Quotas** | `compute.regions.list` | Fetches live `limit`, `usage`, and `free` capacity for On-Demand (`NVIDIA_*_GPUS`) and Spot (`PREEMPTIBLE_NVIDIA_*_GPUS`) quotas across `EU`, `US`, `APAC`, or `GLOBAL`. |
| **2. Zone Hardware Catalog** | `compute.acceleratorTypes.aggregatedList` | Maps every zone physically offering the requested GPU and fallback accelerators. |
| **3. Idle Existing Reservations** | `compute.reservations.aggregatedList` | Discovers already-paid, unused GPU reservations (`count - in_use_count`) you can launch into immediately without new quota. |
| **4. 48-Hour Stockout Telemetry** | `logging.entries.list` | Scans Cloud Logging over the last 48 hours for `ZONE_RESOURCE_POOL_EXHAUSTED` events per zone and penalizes congested zones. |
| **5. Live Spot Capacity Advisor** | `compute/beta/.../advice/capacity` | Queries Google Cloud's real-time Spot **obtainability score (`0–100%`)** and **estimated uptime** per candidate zone (included in Read-Only `roles/compute.viewer`). |
| **6. Calendar Mode Future Windows** | `compute/v1/.../advice/calendarMode` | Probes 1–90 day future reservation availability windows on **B200, H200, H100 Mega, and H100** (`check_future_capacity` tool & Web UI drawer), generating ready-to-run `gcloud compute future-reservations create` commands. |

Each hunt also evaluates **cross-region GCS bucket egress** (if `gcs_bucket_region` is provided), calculates cost using the exact resolved GCP machine shape, saves a snapshot in Firestore, and outputs ready-to-run `gcloud` commands, direct GCP Console deep-links, and a **GTM Escalation JSON** bundle when Google quota uplift or a Future Reservation is needed.

> **Honest GCP Platform Boundary:** Google Cloud does **not** expose a generic API returning an exact live count of unallocated On-Demand physical GPUs per zone. Combining quotas, hardware catalogs, idle reservations, 48-hour stockout logs, live Spot Capacity Advisor scores, and Calendar Mode future windows provides the strongest signal GCP offers without creating billable VMs.

---

## 2. Architecture & Data Flow

```mermaid
flowchart LR
    C["Claude (Web / Desktop / Mobile / Code) & Gemini CLI"] -- "HTTPS + OAuth 2.1 Bearer" --> GW["GCP API Gateway (capacity-hunter-gw)"]
    GW -- "IAM OIDC Token + X-Forwarded-Authorization" --> CR["IAM-Private Cloud Run (gpu-hunter-web-mcp)"]
    CR --> SM["Secret Manager (OAuth Secrets)"]
    CR --> CE["Compute Engine API (Quotas / Zones / Reservations / Advice)"]
    CR --> CL["Cloud Logging API (48h Stockout Events)"]
    CR --> FS["Firestore Native ('gpu-hunter' DB)"]
    CR -. "Opt-In (--with-vertex-chat)" .-> VA["Vertex AI (Claude Sonnet)"]
```

- **Zero third-party backend:** All infrastructure runs strictly inside your GCP project. Nothing is sent to any external server other than the MCP tool results returned to your own AI client session.
- **No `project_id` friction:** MCP tools automatically default to the deployed project (`GOOGLE_CLOUD_PROJECT`) unless you explicitly target a different project.
- **Local IAM bridge option:** You can also connect **Claude Desktop**, **Claude Code**, and **Gemini CLI** directly to private Cloud Run via `./connect_claude.sh` (`gcloud` IAM tokens), or open the **Web Dashboard** via `gcloud run services proxy`.

---

## 3. Total Transparency: Every GCP API Enabled

`./deploy.sh` displays this exact API list at the **Pre-Flight Consent Gate** and waits for your explicit `(y/N)` approval before enabling anything.

| API | When Enabled | Purpose |
| :--- | :--- | :--- |
| `cloudresourcemanager.googleapis.com` | Always (Bootstrap) | Reads project metadata and IAM policy bindings during Terraform execution. |
| `serviceusage.googleapis.com` | Always (Bootstrap) | Checks active services and enables only the required APIs. |
| `compute.googleapis.com` | Always | Reads regions, quotas, accelerators, reservations, Spot Capacity Advisor, and Calendar Mode (and creates/deletes VMs or Reservations only if you opt in and approve). |
| `logging.googleapis.com` | Always | Queries last 48 hours of `ZONE_RESOURCE_POOL_EXHAUSTED` stockout logs. |
| `firestore.googleapis.com` | Always | Hosts the isolated `gpu-hunter` Native database for hunts, proposals, and OAuth state. |
| `run.googleapis.com` | Always | Runs the `gpu-hunter-web-mcp` container (Web Dashboard + Streamable HTTP `/mcp` server). |
| `iam.googleapis.com` | Always | Creates dedicated, least-privilege Service Accounts (`gpu-hunter-sa` and `gpu-hunter-apigw-sa`). |
| `artifactregistry.googleapis.com` | Always | Hosts the `gpu-hunter` Docker repository inside your project. |
| `cloudbuild.googleapis.com` | Always | Remote container build fallback inside your project if local `docker push` is unavailable (covered by Pre-Flight consent, or prompted separately in `--step-by-step` mode). |
| `secretmanager.googleapis.com` | Default `api_gateway` & `--direct` *(skipped in `--iam`)* | Stores OAuth secrets (`MCP_OAUTH_PASSCODE`, `MCP_SESSION_SECRET`, `OIDC_CLIENT_SECRET`) encrypted in Secret Manager instead of plaintext Cloud Run env vars. |
| `apigateway.googleapis.com` | Default `api_gateway` mode only *(skipped in `--iam` / `--direct`)* | Creates the governed HTTPS front door (`capacity-hunter-gw`) in front of IAM-private Cloud Run. |
| `servicemanagement.googleapis.com` | Default `api_gateway` mode only *(skipped in `--iam` / `--direct`)* | Manages the OpenAPI 2.0 specification (`spec.yaml`) and the Gateway's managed service (`*.apigateway.<project>.cloud.goog`). |
| `servicecontrol.googleapis.com` | Default `api_gateway` mode only *(skipped in `--iam` / `--direct`)* | Enforces API Gateway runtime service control and request telemetry. |
| `aiplatform.googleapis.com` | **Opt-In only (`--with-vertex-chat`)** | Powers the optional in-app Web UI **Tab 2 Vertex AI Chat** (disabled by default to keep InfoSec reviews lean). |

*Default API totals: **13 APIs** in default `api_gateway` mode (`9` in `--iam`, `10` in `--direct`; `+1` only if `--with-vertex-chat` is passed).*

---

## 4. Total Transparency: GCP Resources & IAM Permissions Granted

`./deploy.sh` displays this exact resource and IAM permission summary at the **Pre-Flight Consent Gate** and executes unattended once you approve (`y`). Pass `./deploy.sh --step-by-step` if you prefer to review and manually type `yes` on every Terraform plan diff.

### GCP Resources Created
| Resource | Name / Location | Notes |
| :--- | :--- | :--- |
| **Artifact Registry Repo** | `gpu-hunter` (`<region>`) | Stores the `gpu-hunter-web-mcp:latest` Docker image inside your project. |
| **Firestore Native Database** | `gpu-hunter` (`eur3` default) | Strictly isolated from `(default)` (`delete_protection_state = "DELETE_PROTECTION_DISABLED"` so `./destroy.sh` cleans up cleanly). |
| **Secret Manager Secrets** | `capacity-hunter-*` | *(OAuth modes only)* Holds Connector Access Code, HMAC session secret, and optional OIDC client secret. |
| **Runtime Service Account** | `gpu-hunter-sa@<project>.iam.gserviceaccount.com` | Dedicated identity for the Cloud Run container. |
| **Gateway Service Account** | `gpu-hunter-apigw-sa@<project>.iam.gserviceaccount.com` | *(Default `api_gateway` mode only)* Dedicated identity used by API Gateway to invoke Cloud Run via IAM. |
| **Cloud Run v2 Service** | `gpu-hunter-web-mcp` (`<region>`) | `1 vCPU`, `1 GiB` RAM, startup CPU boost, `deletion_protection = false`. Scales to zero when idle. |
| **GCP API Gateway** | `capacity-hunter-gw` + `capacity-hunter-api` | *(Default `api_gateway` mode only)* Strict OpenAPI 2.0 allowlist (`x-google-allow: configured` — explicit paths only). |

### Exact IAM Roles Granted
| Principal | Role(s) | Scope | When Granted |
| :--- | :--- | :--- | :--- |
| `gpu-hunter-sa` | `roles/compute.viewer`<br>`roles/logging.viewer`<br>`roles/datastore.user` | Project | Always (Strict Read-Only default — includes Spot Capacity Advisor, `$0` compute spend risk). |
| `gpu-hunter-sa` | `roles/secretmanager.secretAccessor` | Individual `capacity-hunter-*` secrets only | Default `api_gateway` & `--direct` modes (never project-wide). |
| `gpu-hunter-sa` | `roles/aiplatform.user` | Project | **Only** if `--with-vertex-chat` is passed. |
| `gpu-hunter-sa` | `roles/compute.instanceAdmin.v1`<br>`roles/compute.futureReservationUser` | Project | **Only** if you answer `y` to prompt 4 (Live Provisioning — enables VM create/delete, Reservation create, and Calendar Mode checks). |
| `gpu-hunter-apigw-sa` | `roles/run.invoker` | `gpu-hunter-web-mcp` Cloud Run service only | Default `api_gateway` mode only (no project-wide roles). |
| Authorized user(s) | `roles/run.invoker` | `gpu-hunter-web-mcp` Cloud Run service only | Always (supports single user or comma-separated teams via `--users`). |

---

## 5. Organization Policy & Zero-Public-IP Compatibility Matrix

| GCP Security Control | How Capacity Hunter Complies | Supported Mode |
| :--- | :--- | :--- |
| `constraints/iam.allowedPolicyMemberDomains` | **100% compliant.** Never grants `allUsers` or `allAuthenticatedUsers` IAM bindings on Cloud Run. | All modes |
| `constraints/run.managed.requireInvokerIam` | **100% compliant.** Cloud Run keeps `invoker_iam_disabled = false`. Only `gpu-hunter-apigw-sa` and authorized IAM users hold `roles/run.invoker`. | Default (`api_gateway`) & `--iam` |
| `constraints/run.allowedIngress` / **Zero Public IP on Cloud Run** | **Important distinction:** GCP API Gateway connects to Cloud Run outside your VPC, so default `api_gateway` mode requires `cloud_run_ingress = "INGRESS_TRAFFIC_ALL"` *(still 100% IAM-authenticated; direct internet requests return `403`)*. If your org forbids `INGRESS_TRAFFIC_ALL`, set `cloud_run_ingress = "INGRESS_TRAFFIC_INTERNAL_ONLY"` with `access_mode = "iam"` (VPC/VPN/Cloud Workstations via `./connect_claude.sh`), or `cloud_run_ingress = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"` behind a corporate HTTPS Load Balancer + Cloud Armor (allowlisting Anthropic egress ranges `160.79.104.0/21` and `153.61.208.0/20`). | Terraform `cloud_run_ingress` variable |

---

## 6. Authentication & Spend-Safety Controls

- **OAuth 2.1 + PKCE (`S256`) + MCP 2026 CIMD & DCR:** Supports Client ID Metadata Documents (`client_id_metadata_document_supported: true`), Dynamic Client Registration (`/oauth/register`), static pre-registered clients, RFC 9207 `iss`, rotating single-use refresh tokens, and RFC 7009 token revocation (`/oauth/revoke`).
- **Google Cloud Secret Manager Storage:** OAuth Connector Access Codes, HMAC session signing keys, and Corporate OIDC Client Secrets are stored in Secret Manager and mounted into Cloud Run via `secret_key_ref` with per-secret IAM bindings.
- **Connection-Time Verification (Default) or Corporate OIDC SSO (`--sso`):**
  - By default, `./deploy.sh` auto-generates a 24-character **Connector Access Code** so authorized team members verify their identity directly inside Claude's or Gemini CLI's OAuth flow with zero pre-setup.
  - Passing `--sso` enables **Google Workspace ("Sign in with Google")** or any corporate OIDC IdP (Okta, Microsoft Entra ID) with MFA, upstream PKCE + `nonce`, `email_verified=true`, and corporate hosted-domain (`hd`) enforcement.
- **Dual-Layer Gateway Verification & SSRF Guards:** Cloud Run verifies the outer Google-signed OIDC token belongs to `gpu-hunter-apigw-sa` before inspecting `X-Forwarded-Authorization`, rejects gateway tokens as user identities, binds all user-scoped tools to `CURRENT_AUTH_EMAIL`, and blocks loopback/RFC1918/metadata IPs on CIMD fetches.
- **Human-in-the-Loop Provisioning Guardrails & Accurate Operation Polling:**
  - `propose_gpu_provisioning` spends `$0` and records exact resolved `machine_type`, `vm_count`, `total_gpus`, and estimated hourly cost in Firestore (`AWAITING_APPROVAL`).
  - Calling `approve_gpu_request` from AI chat requires explicitly echoing `confirm_resource_name` after reviewing cost — or pass `--web-ui-approval-only` (`allow_chat_approval = false`) to lock live spend approvals strictly to clicking **Accept** in the Web Dashboard.
  - Provisioning waits for the Compute Engine zone operation to complete (`op.result()`), accurately recording `PROVISIONED`, `PROVISIONING` (if still in progress after 90s), or `FAILED` with the real GCP stockout/quota error.

---

## 7. Available MCP Tools (8 Tools)

| Tool Name | Effect | Description |
| :--- | :--- | :--- |
| `hunt_gpu_capacity` | Read-Only *(saves snapshot)* | Probes regional quotas, zones, idle reservations, 48h stockouts, and **live Spot Capacity Advisor scores** across 8 GPU families (`B200` through `T4`). Defaults `project_id` to the deployed project. |
| `check_future_capacity` | Read-Only | Queries **GCP Calendar Mode (`advice.calendarMode`)** for 1–90 day future reservation windows on `B200`, `H200`, `H100 Mega`, and `H100`. |
| `list_recent_hunts` | Read-Only | Lists recent saved capacity hunt snapshots from Firestore. |
| `propose_gpu_provisioning` | `$0` Firestore Proposal | Creates an `AWAITING_APPROVAL` proposal with exact machine-type sizing for a `VM_INSTANCE` (`ON_DEMAND`, `SPOT`, `DWS_FLEX_START`) or `RESERVATION` (`ON_DEMAND` only). |
| `list_my_requests` | Read-Only | Lists provisioning proposals and live resources owned strictly by your authenticated email. |
| `approve_gpu_request` | **Mutating (GCP Spend)** | Claims an `AWAITING_APPROVAL` proposal via Firestore transaction, enforces `confirm_resource_name` in chat (or Web-UI-only lock), waits for GCP operation completion, and records final status. |
| `decline_gpu_request` | `$0` State Update | Marks an `AWAITING_APPROVAL` proposal as `DECLINED`. |
| `delete_gpu_request` | **Mutating (Stops Billing)** | Deletes live `PROVISIONED` or `PROVISIONING` Compute Engine VMs/Reservations **first** to stop billing, then removes the Firestore record. |

---

## 8. Step-by-Step Quickstart

### 1. Deploy into Your GCP Project (Cloud Shell or Local Terminal)
```bash
git clone https://github.com/cloud-gtm/gcp-capacity-hunter.git
cd gcp-capacity-hunter
./deploy.sh
```
Answer the **4 prompts** using `↑`/`↓` arrows and `Enter`:
1. **Target GCP Project**
2. **GCP Region**
3. **Authorized user email(s)** *(select your account, enter comma-separated team emails, or pass `--users "alice@co.com,bob@co.com"`)*
4. **Live VM/Reservation provisioning? (`y/N`)** — press `Enter` for Read-Only (`$0` compute risk), or `y` to allow creating VMs/Reservations after explicit approval.

Review the **Pre-Flight Summary**, type `y` once, and let the installer run unattended end-to-end (~5–10 minutes on first API Gateway deployment). At completion, `./deploy.sh` prints your **Remote MCP URL**, **Web Dashboard URL**, and **Connector Access Code**. *(Prefer manual confirmation at every Terraform plan diff and Cloud Build step? Run `./deploy.sh --step-by-step`.)*

### 2. Connect to Claude (Web, Chromebook, Desktop & Mobile)
1. Open [claude.ai](https://claude.ai) (or Claude Desktop) $\rightarrow$ **Customize / Settings** $\rightarrow$ **Connectors** $\rightarrow$ **Add custom connector**.
2. Enter **Name:** `Capacity Hunter` and **Remote MCP Server URL:** `https://<your-gateway-url>/mcp` *(leave OAuth Client ID/Secret blank)*.
3. Click **Add**, then click **Connect**.
4. In the browser popup, enter your **authorized email** and **Connector Access Code** (or click **Sign in with Google** in `--sso` mode), then click **Approve & Connect**.

### 3. Connect to Gemini CLI
```bash
gemini mcp add --transport http capacity-hunter https://<your-gateway-url>/mcp
```
Launch `gemini` and run `/mcp auth capacity-hunter` to complete OAuth sign-in in your browser (or use `./connect_claude.sh <YOUR_CLOUD_RUN_URL>` in `--iam` mode for local `gcloud` IAM auth across Claude Desktop, Claude Code, and Gemini CLI).

### 4. Installer Flags & Utilities
- **Print active URLs, Access Code & Gemini command anytime:** `./deploy.sh --show-info`
- **Authorize a team of users:** `./deploy.sh --users "alice@company.com,bob@company.com"`
- **Rotate Connector Access Code:** `./deploy.sh --rotate-code`
- **Enable Corporate OIDC SSO (Google Workspace / Okta / Entra):** `./deploy.sh --sso`
- **Lock live spend approvals strictly to Web Dashboard clicks:** `./deploy.sh --web-ui-approval-only`
- **Opt in to Web UI Tab 2 Vertex AI Chat:** `./deploy.sh --with-vertex-chat` *(enable Claude Sonnet in Vertex AI Model Garden)*
- **Strict Private IAM only (9 APIs, zero public HTTPS endpoint):** `./deploy.sh --iam`
- **Review & confirm every Terraform/Cloud Build step manually:** `./deploy.sh --step-by-step`

---

## 9. Cost Transparency & Clean Uninstall

- **Idle infrastructure cost:** Cloud Run scales to zero when unused (`$0` idle compute). Firestore (`gpu-hunter`) and API Gateway remain within GCP free tiers for normal probing volumes; Secret Manager costs ~$0.06/active secret/month (~$0.12/mo for passcode + session key), and Artifact Registry costs a few pennies/month.
- **Compute/GPU spend:** Strictly `$0` unless you opt in to Live Provisioning **and** explicitly confirm/approve a proposal. Deleting a provisioned request terminates the VM/Reservation immediately.
- **Full Teardown (works even from a fresh Cloud Shell without local Terraform state):**
  ```bash
  ./destroy.sh
  ```
  Select the Project and Region, review the Teardown Summary, and confirm `y`. Removes API Gateway, Cloud Run, Secret Manager secrets (`capacity-hunter-*`), the isolated `gpu-hunter` Firestore DB, Artifact Registry, and dedicated Service Accounts. *(Enabled GCP APIs remain enabled via `disable_on_destroy = false` so shared workloads in your project are never disrupted.)*

---

## Disclaimer
Copyright 2026 Google LLC. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.
