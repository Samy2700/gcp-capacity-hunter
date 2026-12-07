#!/usr/bin/env bash
set -euo pipefail

DEFAULT_PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
read -rp "GCP Project ID to tear down [${DEFAULT_PROJECT}]: " INPUT_PROJECT
PROJECT_ID="${INPUT_PROJECT:-$DEFAULT_PROJECT}"

read -rp "GCP Region [europe-west1]: " INPUT_REGION
REGION="${INPUT_REGION:-europe-west1}"

IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gpu-hunter/gpu-hunter-web-mcp:latest"

GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
if [[ -z "${GOOGLE_OAUTH_ACCESS_TOKEN}" ]]; then
  echo "Error: Could not obtain gcloud access token. Run 'gcloud auth login' first."
  exit 1
fi
export GOOGLE_OAUTH_ACCESS_TOKEN

pushd terraform >/dev/null
terraform destroy \
  -var="project_id=${PROJECT_ID}" \
  -var="region=${REGION}" \
  -var="image_uri=${IMAGE_URI}"
popd >/dev/null
