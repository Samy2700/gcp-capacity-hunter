# Capacity Hunter

Discover available GCP GPUs, check regional On-Demand & Spot quotas, and manage approval-gated provisioning — **100% inside your own GCP project**.

### Two Supported Access Modes
1. **Remote Custom Connector (`claude.ai` + Desktop + Mobile — OAuth 2.1 + PKCE):**
   Deploy with `./deploy.sh` and answer **`y`** to step 5. Paste one URL (`https://<your-service>.run.app/mcp`) into **claude.ai $\rightarrow$ Customize $\rightarrow$ Connectors**, sign in once with your email + Connector Access Code, and use it across **claude.ai Web, Chromebook, Claude Desktop, and Mobile**.
2. **Strict Private IAM Mode (Default — Zero Public Endpoint):**
   Cloud Run stays 100% private behind GCP IAM (`roles/run.invoker`). Use the Web UI over `gcloud run services proxy` or connect Claude Desktop / Claude Code locally via `./connect_claude.sh`.

### Security & Trust Guarantees
- **Customer-owned infra:** Cloud Run, Firestore, Vertex AI (Claude), and Service Accounts run inside your GCP project.
- **Read-Only by default:** Uses `roles/compute.viewer` (`$0` compute spend risk) unless you explicitly opt in to live provisioning during install.
- **Human-in-the-loop approvals:** Provisioning requests enter `AWAITING_APPROVAL` and require explicit Accept before spending.
- **Clean exit:** Remove everything at any time with `./destroy.sh`.

---

## 3-Step Setup

### 1. (Optional) Enable Claude Sonnet 4.6 in Vertex AI Model Garden
Needed only for the built-in Tab 2 Web Chat: open **Vertex AI $\rightarrow$ Model Garden**, search **Claude Sonnet 4.6**, and click **Enable**.

### 2. Deploy into Your GCP Project (In Cloud Shell or Locally)
```bash
./deploy.sh
```
The installer auto-detects your active GCP projects, regions, and `gcloud` accounts with arrow-key selection, asks for explicit pre-flight approval before enabling APIs, and deploys Artifact Registry, an isolated `gpu-hunter` Firestore database, a least-privilege Service Account, and Cloud Run.

### 3. Connect & Use
- **Option A — `claude.ai` Remote Custom Connector (Web, Chromebook, Desktop, Mobile):**
  1. Open [claude.ai](https://claude.ai) $\rightarrow$ **Customize** $\rightarrow$ **Connectors** $\rightarrow$ **Add custom connector**.
  2. Enter `https://<YOUR_CLOUD_RUN_URL>/mcp`.
  3. Click **Connect** and sign in with your authorized email and the **Connector Access Code** printed by `./deploy.sh`.
- **Option B — Web UI / Local Claude Desktop & Claude Code (Private IAM or OAuth):**
  - **Web UI (Private IAM):** Run the `gcloud run services proxy ...` command printed by `./deploy.sh` and open port `8081`. (In OAuth mode, open `<YOUR_CLOUD_RUN_URL>` directly and sign in.)
  - **Claude Desktop / Claude Code:**
    ```bash
    ./connect_claude.sh <YOUR_CLOUD_RUN_URL>
    ```
- **Uninstall:** Run `./destroy.sh`.

---

## Disclaimer
Copyright 2026 Google LLC. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.
