# Approach B — Terraform Customer Deployment

Deploys **GPU Hunter for Claude** completely inside a customer's own GCP project:
- Enables Compute, Logging, Firestore, Vertex AI, and Cloud Run APIs
- Creates a Firestore Native database
- Creates `gpu-hunter-sa` with least-privilege read-only Compute/Logging + Firestore + Vertex AI roles
- Deploys `gpu-hunter-web-mcp` to Cloud Run (serving Web UI at `/` and MCP Server at `/mcp` and `/mcp/`)

## Usage

1. *(Optional, for in-app Tab 2 Chat)* Enable **Claude Sonnet 4.6** once in Vertex AI Model Garden for the target project.
2. Deploy with Terraform:

**Mode 1 — Strict Private IAM (default):**
```bash
cd terraform
terraform init
terraform apply \
  -var="project_id=YOUR_CUSTOMER_PROJECT_ID" \
  -var="image_uri=europe-west1-docker.pkg.dev/YOUR_CUSTOMER_PROJECT_ID/gpu-hunter/gpu-hunter-web-mcp:latest" \
  -var='authorized_members=["user:you@company.com"]'
```

**Mode 2 — `claude.ai` Web / Desktop / Mobile Custom Connector (OAuth 2.1 + PKCE):**
```bash
cd terraform
terraform init
terraform apply \
  -var="project_id=YOUR_CUSTOMER_PROJECT_ID" \
  -var="image_uri=europe-west1-docker.pkg.dev/YOUR_CUSTOMER_PROJECT_ID/gpu-hunter/gpu-hunter-web-mcp:latest" \
  -var='authorized_members=["user:you@company.com"]' \
  -var="enable_claude_ai_connector=true" \
  -var="oauth_passcode=YOUR_STRONG_PASSCODE" \
  -var="default_user_email=you@company.com"
```
Then add `https://<cloud_run_url>/mcp` in `claude.ai` **Customize → Connectors → Add custom connector**.

3. For Private IAM mode, tunnel locally to connect **Web UI** (`http://127.0.0.1:8081`) or **Claude Code** (`http://127.0.0.1:8081/mcp`):
```bash
gcloud run services proxy gpu-hunter-web-mcp --project=YOUR_CUSTOMER_PROJECT_ID --region=europe-west1 --port=8081
claude mcp add --transport http gcp-gpu-hunter http://127.0.0.1:8081/mcp
```
