# Capacity Hunter — 60-Second Google Cloud Shell Walkthrough

Welcome! This guided walkthrough deploys **Capacity Hunter** (serving **both** Claude and the Google Antigravity Plugin from one zero-trust Cloud Run backend inside your own GCP project).

---

## Step 1: Select Your GCP Project

Set your active project in Cloud Shell:

```bash
gcloud config set project YOUR_PROJECT_ID
```

---

## Step 2: Deploy in ~60 Seconds (Pre-Built Image, Zero Docker Build)

Run `./deploy.sh` using the pre-built container image (skips `docker build`, Cloud Build, and Artifact Registry setup):

```bash
./deploy.sh --prebuilt-image --auto-connect
```

> **Air-gapped / custom build?** Omit `--prebuilt-image` (or pass `--build-from-source`) to build the container locally inside your GCP project.

> **Enterprise SSO?** Add `--sso` to sign in via Google Workspace or Okta OIDC instead of passcodes.

> **Multi-project & FinOps guardrails?** Pass:
> `--target-projects="proj-a,proj-b" --org-max-hourly-usd=200 --peer-approval-above-usd=25`

---

## Step 3: Connect Claude and/or Google Antigravity

- **Claude (`claude.ai` / Desktop / Mobile):** Copy the **Remote MCP Server URL** (`https://...gateway.dev/mcp`) printed at the end of `./deploy.sh` into **Claude → Settings → Connectors → Add custom connector**.
- **Google Antigravity:** Install the `antigravity-plugin/` plugin — if you ran with `--auto-connect`, it is already linked! Otherwise ask chat:
  *"Connect Capacity Hunter to `https://<your-gateway>.gateway.dev`"* (supports Passcode, Corporate SSO, and `gcloud` IAM).

---

## Clean Up Anytime

```bash
./destroy.sh
```
