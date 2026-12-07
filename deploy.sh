#!/usr/bin/env bash
set -euo pipefail

echo "========================================================"
echo "  GPU Hunter for Claude on GCP — Approach B Installer"
echo "  100% inside your GCP project. Zero external data flow."
echo "========================================================"
echo ""

DEFAULT_PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
DEFAULT_USER="$(gcloud config get-value account 2>/dev/null || true)"

read -rp "1) Target GCP Project ID [${DEFAULT_PROJECT}]: " INPUT_PROJECT
PROJECT_ID="${INPUT_PROJECT:-$DEFAULT_PROJECT}"
if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: GCP Project ID is required."
  exit 1
fi

read -rp "2) GCP Region [europe-west1]: " INPUT_REGION
REGION="${INPUT_REGION:-europe-west1}"

read -rp "3) Authorized user email [${DEFAULT_USER}]: " INPUT_USER
USER_EMAIL="${INPUT_USER:-$DEFAULT_USER}"

read -rp "4) Enable live VM/Reservation provisioning? (y/N — default N = Read-Only): " INPUT_LIVE
if [[ "${INPUT_LIVE,,}" == "y" || "${INPUT_LIVE,,}" == "yes" ]]; then
  ENABLE_LIVE="true"
  echo "   -> Mode: LIVE PROVISIONING ENABLED (requires Accept in UI before spending)"
else
  ENABLE_LIVE="false"
  echo "   -> Mode: STRICT READ-ONLY (Safe default, \$0 compute spend risk)"
fi

read -rp "5) Enable claude.ai Web/Desktop/Mobile Custom Connector (OAuth 2.1)? (y/N — default N = Strict Private IAM): " INPUT_CONNECTOR
OAUTH_PASSCODE=""
if [[ "${INPUT_CONNECTOR,,}" == "y" || "${INPUT_CONNECTOR,,}" == "yes" ]]; then
  ENABLE_CONNECTOR="true"
  read -rsp "   Connector Access Code (press Enter to auto-generate): " INPUT_PASSCODE
  echo ""
  if [[ -n "$INPUT_PASSCODE" ]]; then
    OAUTH_PASSCODE="$INPUT_PASSCODE"
  else
    OAUTH_PASSCODE="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
  fi
  echo "   -> Auth: OAuth 2.1 + PKCE Custom Connector (works on claude.ai, Chromebook, Desktop & Mobile)"
else
  ENABLE_CONNECTOR="false"
  echo "   -> Auth: STRICT PRIVATE IAM (Cloud Run private; access via proxy or connect_claude.sh)"
fi

IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gpu-hunter/gpu-hunter-web-mcp:latest"
TF_VARS=(
  -var="project_id=${PROJECT_ID}"
  -var="region=${REGION}"
  -var="image_uri=${IMAGE_URI}"
  -var="enable_live_provisioning=${ENABLE_LIVE}"
  -var="enable_claude_ai_connector=${ENABLE_CONNECTOR}"
  -var="oauth_passcode=${OAUTH_PASSCODE}"
  -var="default_user_email=${USER_EMAIL}"
  -var="authorized_members=[\"user:${USER_EMAIL}\"]"
)

refresh_gcp_token() {
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
  if [[ -z "${GOOGLE_OAUTH_ACCESS_TOKEN}" ]]; then
    echo "Error: Could not obtain gcloud access token. Run 'gcloud auth login' first."
    exit 1
  fi
  export GOOGLE_OAUTH_ACCESS_TOKEN
}

tf_import_if_missing() {
  local addr="$1"
  local import_id="$2"
  if ! terraform state show "$addr" >/dev/null 2>&1; then
    terraform import "${TF_VARS[@]}" "$addr" "$import_id" >/dev/null 2>&1 || true
  fi
}

echo ""
echo "[Step 1/3] Initializing Terraform & creating Artifact Registry in ${PROJECT_ID}..."
refresh_gcp_token
pushd terraform >/dev/null
terraform init -upgrade >/dev/null
tf_import_if_missing \
  "google_artifact_registry_repository.gpu_hunter_repo" \
  "projects/${PROJECT_ID}/locations/${REGION}/repositories/gpu-hunter"
terraform apply -auto-approve \
  -target=google_project_service.apis \
  -target=google_artifact_registry_repository.gpu_hunter_repo \
  "${TF_VARS[@]}"
popd >/dev/null

echo ""
echo "[Step 2/3] Building & pushing container image inside your project..."
if command -v docker >/dev/null 2>&1; then
  gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet
  docker build -t "${IMAGE_URI}" .
  docker push "${IMAGE_URI}"
else
  gcloud builds submit --project "${PROJECT_ID}" --tag "${IMAGE_URI}" .
fi

echo ""
echo "[Step 3/3] Deploying Firestore, least-privilege Service Account, & Cloud Run..."
refresh_gcp_token
pushd terraform >/dev/null
tf_import_if_missing \
  "google_firestore_database.default" \
  "projects/${PROJECT_ID}/databases/gpu-hunter"
tf_import_if_missing \
  "google_service_account.gpu_hunter_sa" \
  "projects/${PROJECT_ID}/serviceAccounts/gpu-hunter-sa@${PROJECT_ID}.iam.gserviceaccount.com"
tf_import_if_missing \
  "google_cloud_run_v2_service.gpu_hunter" \
  "projects/${PROJECT_ID}/locations/${REGION}/services/gpu-hunter-web-mcp"
if ! terraform apply -auto-approve "${TF_VARS[@]}"; then
  popd >/dev/null
  if [[ "${ENABLE_CONNECTOR}" == "true" ]]; then
    echo ""
    echo "Tip: If Terraform failed adding 'allUsers' due to an organization policy (constraints/iam.allowedPolicyMemberDomains),"
    echo "re-run ./deploy.sh and answer 'N' to step 5 for Strict Private IAM mode, or deploy to a project without that restriction."
  fi
  exit 1
fi
CLOUD_RUN_URL="$(terraform output -raw cloud_run_url)"
popd >/dev/null

echo ""
echo "========================================================"
echo "  Deployment Complete!"
echo "========================================================"
if [[ "${ENABLE_CONNECTOR}" == "true" ]]; then
  echo "  Web UI (OAuth login): ${CLOUD_RUN_URL}"
  echo "  MCP Connector URL:    ${CLOUD_RUN_URL}/mcp"
  echo "  Authorized Email:     ${USER_EMAIL}"
  echo "  Connector Access Code: ${OAUTH_PASSCODE}"
  echo ""
  echo "  -> Connect claude.ai (syncs across Web, Chromebook, Desktop & Mobile):"
  echo "     1. Open https://claude.ai -> Customize -> Connectors -> Add custom connector"
  echo "     2. Name: GCP Capacity Hunter"
  echo "     3. Remote MCP Server URL: ${CLOUD_RUN_URL}/mcp"
  echo "     4. Click Connect, then sign in with your email + Connector Access Code above."
  echo ""
  echo "  -> (Optional) Connect local Claude Desktop / Claude Code via gcloud IAM:"
  echo "     ./connect_claude.sh ${CLOUD_RUN_URL}"
else
  echo "  Web UI (private):  ${CLOUD_RUN_URL}"
  echo "  MCP Endpoint:      ${CLOUD_RUN_URL}/mcp/"
  echo ""
  echo "  -> Open the Web UI securely:"
  echo "     gcloud run services proxy gpu-hunter-web-mcp --project=${PROJECT_ID} --region=${REGION} --port=8081"
  echo ""
  echo "  -> Connect Claude Desktop / Claude Code (zero JSON editing):"
  echo "     ./connect_claude.sh ${CLOUD_RUN_URL}"
fi
echo "========================================================"
