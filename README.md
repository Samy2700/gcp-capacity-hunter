# GPU Hunter for Claude on GCP (Approach B — Self-Hosted)

Discover available GCP GPUs, check regional On-Demand & Spot quotas, and manage approval-gated provisioning — **100% inside your own GCP project**.

### Security & Trust Guarantees
- **Zero external data flow:** Cloud Run, Firestore, Vertex AI (Claude), and Service Accounts stay strictly inside your GCP project perimeter.
- **Read-Only by default:** Uses `roles/compute.viewer` (`$0` compute spend risk) unless you explicitly opt in to live provisioning during install.
- **Clean exit:** Remove everything at any time with `./destroy.sh`.

---

## 3-Step Setup

### 1. Enable Claude Sonnet 4.6 in Vertex AI Model Garden
Open **Vertex AI $\rightarrow$ Model Garden**, search **Claude Sonnet 4.6**, and click **Enable** for your project.

### 2. Deploy into Your GCP Project (In Cloud Shell or Locally)
```bash
./deploy.sh
```
This creates your Artifact Registry repo, builds the container, sets up Firestore + a least-privilege Service Account, and deploys a private Cloud Run service.

### 3. Use It
- **Web UI (Form + Claude Chat + Approvals):** Run the `gcloud run services proxy ...` command printed by `./deploy.sh` and open port `8081`.
- **Claude Desktop (Zero JSON Editing):** Run on your laptop:
  ```bash
  ./connect_claude.sh <YOUR_CLOUD_RUN_URL>
  ```
- **Uninstall:** Run `./destroy.sh`.

---

## Disclaimer
Copyright 2026 Google LLC. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.
