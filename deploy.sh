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

IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gpu-hunter/gpu-hunter-web-mcp:latest"
TF_VARS=(
  -var="project_id=${PROJECT_ID}"
  -var="region=${REGION}"
  -var="image_uri=${IMAGE_URI}"
  -var="enable_live_provisioning=${ENABLE_LIVE}"
  -var="authorized_members=[\"user:${USER_EMAIL}\"]"
)

echo ""
echo "[Step 1/3] Initializing Terraform & creating Artifact Registry in ${PROJECT_ID}..."
pushd terraform >/dev/null
terraform init -upgrade >/dev/null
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
echo "[Step 3/3] Deploying Firestore, least-privilege Service Account, & private Cloud Run..."
pushd terraform >/dev/null
terraform apply -auto-approve "${TF_VARS[@]}"
CLOUD_RUN_URL="$(terraform output -raw cloud_run_url)"
popd >/dev/null

echo ""
echo "========================================================"
echo "  Deployment Complete!"
echo "========================================================"
echo "  Web UI (private):  ${CLOUD_RUN_URL}"
echo "  MCP Endpoint:      ${CLOUD_RUN_URL}/mcp/"
echo ""
echo "  -> Open the Web UI securely:"
echo "     gcloud run services proxy gpu-hunter-web-mcp --project=${PROJECT_ID} --region=${REGION} --port=8081"
echo ""
echo "  -> Connect Claude Desktop on your laptop (zero JSON editing):"
echo "     ./connect_claude.sh ${CLOUD_RUN_URL}"
echo "========================================================"
