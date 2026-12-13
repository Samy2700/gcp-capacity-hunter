# Capacity Hunter — Terraform Deployment (v1.0)

Deploys **Capacity Hunter** completely inside a customer's own GCP project:
- Enables only the required GCP APIs:
  - 9 core APIs (7 in Terraform + 2 bootstrap APIs)
  - `+ secretmanager.googleapis.com` when OAuth mode + `use_secret_manager = true` (default)
  - `+ apigateway.googleapis.com`, `servicemanagement.googleapis.com`, `servicecontrol.googleapis.com` when `access_mode = "api_gateway"`
  - `+ aiplatform.googleapis.com` **only** when `enable_vertex_chat = true` (default `false`)
- Stores OAuth credentials (`MCP_OAUTH_PASSCODE`, `MCP_SESSION_SECRET`, `OIDC_CLIENT_SECRET`) in **Google Cloud Secret Manager** with per-secret `roles/secretmanager.secretAccessor` IAM bindings for `gpu-hunter-sa`
- Creates an isolated `gpu-hunter` Firestore Native database
- Creates least-privilege `gpu-hunter-sa` (Read-Only Compute + Spot Capacity Advisor + Logging + Firestore by default; adds `roles/compute.instanceAdmin.v1` + `roles/compute.futureReservationUser` only if `enable_live_provisioning = true`)
- Deploys `gpu-hunter-web-mcp` to Cloud Run (Web UI at `/` + Streamable HTTP MCP at `/mcp`)
- Optionally deploys a governed **GCP API Gateway** (`capacity-hunter-gw`) backed by `gpu-hunter-apigw-sa` so Cloud Run stays **100% IAM-protected** under `constraints/run.managed.requireInvokerIam` and `constraints/iam.allowedPolicyMemberDomains`

## Access Modes

### 1. Enterprise Zero-Trust (`access_mode = "api_gateway"`) — Default in `../deploy.sh`
```bash
cd terraform
terraform init
terraform apply \
  -var="project_id=YOUR_PROJECT_ID" \
  -var="image_uri=europe-west1-docker.pkg.dev/YOUR_PROJECT_ID/gpu-hunter/gpu-hunter-web-mcp:latest" \
  -var='authorized_members=["user:alice@company.com","user:bob@company.com"]' \
  -var="access_mode=api_gateway" \
  -var="oauth_passcode=YOUR_STRONG_PASSCODE_MIN_12_CHARS" \
  -var="oauth_session_secret=YOUR_RANDOM_32_BYTE_SECRET" \
  -var="default_user_email=alice@company.com"
```
*(To use Corporate Google/OIDC SSO instead of `oauth_passcode`, pass `oidc_issuer_url`, `oidc_client_id`, `oidc_client_secret`, and `oidc_allowed_domains`.)*
After first apply, pass `-var="public_base_url=$(terraform output -raw api_gateway_url)"` on update (automated by `../deploy.sh`).

### 2. Strict Private IAM (`access_mode = "iam"`, default Terraform value)
```bash
cd terraform
terraform init
terraform apply \
  -var="project_id=YOUR_PROJECT_ID" \
  -var="image_uri=europe-west1-docker.pkg.dev/YOUR_PROJECT_ID/gpu-hunter/gpu-hunter-web-mcp:latest" \
  -var='authorized_members=["user:alice@company.com"]'
```
Connect locally via `../connect_claude.sh $(terraform output -raw cloud_run_url)` (Claude Desktop, Claude Code & Gemini CLI) or open the Web UI in Chrome via `gcloud run services proxy`.

### 3. Strict Internal-Only / Zero-Public-IP Cloud Run (`constraints/run.allowedIngress`)
If your organization policy forbids `INGRESS_TRAFFIC_ALL` on Cloud Run, combine `access_mode = "iam"` with `cloud_run_ingress`:
- **VPC / VPN / Cloud Workstations only (no public IP ingress):**
  ```bash
  terraform apply \
    -var="project_id=YOUR_PROJECT_ID" \
    -var="image_uri=europe-west1-docker.pkg.dev/YOUR_PROJECT_ID/gpu-hunter/gpu-hunter-web-mcp:latest" \
    -var='authorized_members=["user:alice@company.com"]' \
    -var="access_mode=iam" \
    -var="cloud_run_ingress=INGRESS_TRAFFIC_INTERNAL_ONLY"
  ```
- **Behind a corporate HTTPS Load Balancer + Cloud Armor:**
  Pass `-var="cloud_run_ingress=INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"`.

### 4. Security & Feature Toggles
- **Lock live spend approvals to Web Dashboard clicks only:** `-var="allow_chat_approval=false"`
- **Opt in to in-app Vertex AI Chat (Tab 2):** `-var="enable_vertex_chat=true"`
- **Direct Cloud Run OAuth (`access_mode = "direct_oauth"`):** Sets `invoker_iam_disabled = true` on Cloud Run directly (requires org policy permitting public Cloud Run).
