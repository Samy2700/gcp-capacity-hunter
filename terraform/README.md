# Approach B — Terraform Customer Deployment

Deploys **GPU Hunter for Claude** completely inside a customer's own GCP project:
- Enables Compute, Logging, Firestore, Vertex AI, and Cloud Run APIs
- Creates a Firestore Native database
- Creates `gpu-hunter-sa` with least-privilege read-only Compute/Logging + Firestore + Vertex AI roles
- Deploys `gpu-hunter-web-mcp` to private Cloud Run (serving Web UI at `/` and MCP Server at `/mcp`)

## Usage

1. Enable **Claude Sonnet 4.6** once in Vertex AI Model Garden for the target project.
2. Deploy with Terraform:
```bash
cd terraform
terraform init
terraform apply \
  -var="project_id=YOUR_CUSTOMER_PROJECT_ID" \
  -var="image_uri=europe-west1-docker.pkg.dev/YOUR_CUSTOMER_PROJECT_ID/gpu-hunter/gpu-hunter-web-mcp:latest" \
  -var='authorized_members=["user:you@company.com"]'
```
3. Tunnel locally and connect **Web UI** (`http://127.0.0.1:8081`) or **Claude Code** (`http://127.0.0.1:8081/mcp`):
```bash
gcloud run services proxy gpu-hunter-web-mcp --project=YOUR_CUSTOMER_PROJECT_ID --region=europe-west1 --port=8081
claude mcp add --transport http gcp-gpu-hunter http://127.0.0.1:8081/mcp
```
