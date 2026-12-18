#!/usr/bin/env bash
set -euo pipefail

STEP_BY_STEP="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --step-by-step)
      STEP_BY_STEP="true"
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./destroy.sh [--step-by-step]

Cleanly removes all Capacity Hunter resources from a GCP project:
  - GCP API Gateway (capacity-hunter-gw, configs, capacity-hunter-api)
  - Cloud Run service (gpu-hunter-web-mcp)
  - Secret Manager secrets (capacity-hunter-*)
  - Isolated Firestore Native database (gcp-capacity-hunter)
  - Artifact Registry repository (gpu-hunter)
  - Service Accounts (gpu-hunter-sa, gpu-hunter-apigw-sa)

Works both with local Terraform state AND from a fresh Cloud Shell (via gcloud fallback).
Enabled GCP APIs remain enabled (disable_on_destroy = false) so other workloads are unaffected.
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1 (run './destroy.sh --help' for usage)"
      exit 1
      ;;
  esac
done

echo "========================================================"
echo "  Capacity Hunter v2.0 — Clean GCP Teardown"
echo "========================================================"
echo ""

is_yes() {
  local lower
  lower="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')"
  [[ "$lower" == "y" || "$lower" == "yes" ]]
}

select_from_menu() {
  local prompt="$1"
  local default_val="$2"
  local options_text="$3"

  if ! [[ -t 0 ]] || ! (: </dev/tty) 2>/dev/null; then
    local raw_input=""
    read -rp "${prompt} [${default_val}]: " raw_input
    printf '%s' "${raw_input:-$default_val}"
    return
  fi

  local non_manual_count
  non_manual_count="$(printf '%s\n' "$options_text" | grep -cvE '^(__MANUAL__|$)' || true)"
  if [[ "$non_manual_count" -eq 0 ]]; then
    local manual_input=""
    read -rp "${prompt} [${default_val}]: " manual_input </dev/tty
    printf '%s' "${manual_input:-$default_val}"
    return
  fi

  local selected
  selected="$(python3 - "$prompt" "$options_text" <<'PY'
import os
import select
import shutil
import sys
import termios
import tty

prompt = sys.argv[1]
raw_lines = [line for line in sys.argv[2].splitlines() if line.strip()]
items = []
for line in raw_lines:
    if "\t" in line:
        val, label = line.split("\t", 1)
    else:
        val, label = line, line
    items.append((val.strip(), label.strip()))

tty_r = open("/dev/tty", "rb", buffering=0)
tty_w = open("/dev/tty", "w", encoding="utf-8", buffering=1)
fd = tty_r.fileno()
old_attrs = termios.tcgetattr(fd)
cols = shutil.get_terminal_size((80, 24)).columns
max_label_len = max(20, cols - 6)

MAX_VISIBLE = 10
idx = 0
scroll = 0
has_scroll = len(items) > MAX_VISIBLE
visible_rows = min(len(items), MAX_VISIBLE)
drawn_lines = visible_rows + (1 if has_scroll else 0)


def fit(text: str) -> str:
    if len(text) <= max_label_len:
        return text
    return text[: max_label_len - 3] + "..."


def read_key() -> str:
    b = os.read(fd, 1)
    if b in (b"\r", b"\n"):
        return "ENTER"
    if b == b"\x03":
        return "SIGINT"
    if b == b"k":
        return "UP"
    if b == b"j":
        return "DOWN"
    if b == b"\x1b":
        r, _, _ = select.select([fd], [], [], 0.05)
        if not r:
            return "ESC"
        b2 = os.read(fd, 1)
        if b2 in (b"[", b"O"):
            r2, _, _ = select.select([fd], [], [], 0.05)
            if not r2:
                return "ESC"
            b3 = os.read(fd, 1)
            if b3 == b"A":
                return "UP"
            if b3 == b"B":
                return "DOWN"
    return ""


def render(first: bool = False) -> None:
    global scroll
    if idx < scroll:
        scroll = idx
    elif idx >= scroll + visible_rows:
        scroll = idx - visible_rows + 1

    if not first:
        tty_w.write(f"\033[{drawn_lines}A")

    for row in range(visible_rows):
        i = scroll + row
        _, label = items[i]
        shown = fit(label)
        tty_w.write("\r\033[2K")
        if i == idx:
            tty_w.write(f"  \033[1;36m> {shown}\033[0m\n")
        else:
            tty_w.write(f"    {shown}\n")

    if has_scroll:
        tty_w.write("\r\033[2K")
        tty_w.write(f"  \033[2m({idx + 1}/{len(items)} — use ↑/↓ arrows, Enter to select)\033[0m\n")


try:
    header = fit(f"{prompt} (↑/↓ arrows, Enter to confirm)")
    tty_w.write(f"\033[1m{header}\033[0m\n")
    tty_w.write("\033[?25l")
    tty.setcbreak(fd)
    render(first=True)
    while True:
        key = read_key()
        if key == "UP":
            idx = (idx - 1) % len(items)
            render()
        elif key == "DOWN":
            idx = (idx + 1) % len(items)
            render()
        elif key == "ENTER":
            break
        elif key == "SIGINT":
            raise KeyboardInterrupt

    tty_w.write(f"\033[{drawn_lines + 1}A\r\033[J")
    val, _ = items[idx]
    if val != "__MANUAL__":
        tty_w.write(f"{prompt}: \033[36m{val}\033[0m\n")
except KeyboardInterrupt:
    tty_w.write(f"\033[{drawn_lines + 1}A\r\033[J\033[?25h")
    termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
    sys.exit(130)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
    tty_w.write("\033[?25h")
    tty_r.close()
    tty_w.close()

print(items[idx][0])
PY
)"

  if [[ "$selected" == "__MANUAL__" ]]; then
    local manual_val=""
    read -rp "${prompt} [${default_val}]: " manual_val </dev/tty
    printf '%s' "${manual_val:-$default_val}"
  else
    printf '%s' "$selected"
  fi
}

echo "Detecting your GCP projects and regions..." >&2

DEFAULT_PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
RAW_PROJECTS="$(gcloud projects list --filter="lifecycleState:ACTIVE" --sort-by=projectId --format="value(projectId,name)" 2>/dev/null || true)"
PROJECT_OPTIONS="$(python3 - "$DEFAULT_PROJECT" "$RAW_PROJECTS" <<'PY'
import sys

default_p = sys.argv[1].strip()
raw = sys.argv[2]
entries = []
seen = set()

def add_entry(pid: str, name: str = "", tag: str = "") -> None:
    if not pid or pid in seen:
        return
    seen.add(pid)
    label = f"{pid} ({name})" if (name and name != pid) else pid
    if tag:
        label = f"{label}  [{tag}]"
    entries.append(f"{pid}\t{label}")

parsed = []
for line in raw.splitlines():
    if not line.strip():
        continue
    parts = line.split("\t", 1)
    parsed.append((parts[0].strip(), parts[1].strip() if len(parts) > 1 else ""))

if default_p:
    match_name = next((n for p, n in parsed if p == default_p), "")
    add_entry(default_p, match_name, "current")
for pid, pname in parsed:
    add_entry(pid, pname)
entries.append("__MANUAL__\tEnter project ID manually...")
print("\n".join(entries))
PY
)"

PROJECT_ID="$(select_from_menu "1) GCP Project to tear down" "$DEFAULT_PROJECT" "$PROJECT_OPTIONS")"
if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: GCP Project ID is required."
  exit 1
fi

DEFAULT_REGION="$(gcloud config get-value run/region 2>/dev/null || true)"
if [[ -z "$DEFAULT_REGION" ]]; then
  DEFAULT_REGION="$(gcloud config get-value compute/region 2>/dev/null || true)"
fi
DEFAULT_REGION="${DEFAULT_REGION:-europe-west1}"

REGION_OPTIONS="$(python3 - "$DEFAULT_REGION" <<'PY'
import sys

default_r = sys.argv[1].strip() or "europe-west1"
curated = [
    ("europe-west1", "Europe - Belgium"),
    ("europe-west4", "Europe - Netherlands"),
    ("europe-west2", "Europe - London"),
    ("europe-west3", "Europe - Frankfurt"),
    ("us-central1", "US - Iowa"),
    ("us-east1", "US - South Carolina"),
    ("us-east4", "US - Northern Virginia"),
    ("us-west1", "US - Oregon"),
    ("asia-east1", "APAC - Taiwan"),
    ("asia-northeast1", "APAC - Tokyo"),
    ("asia-southeast1", "APAC - Singapore"),
]
desc_map = dict(curated)
entries = []
seen = set()

def add_reg(r: str, tag: str = "") -> None:
    if not r or r in seen:
        return
    seen.add(r)
    desc = desc_map.get(r, "")
    label = f"{r} ({desc})" if desc else r
    if tag:
        label = f"{label}  [{tag}]"
    entries.append(f"{r}\t{label}")

add_reg(default_r, "default/current")
for reg, _ in curated:
    add_reg(reg)
entries.append("__MANUAL__\tEnter region manually...")
print("\n".join(entries))
PY
)"

REGION="$(select_from_menu "2) GCP Region" "$DEFAULT_REGION" "$REGION_OPTIONS")"
REGION="${REGION:-$DEFAULT_REGION}"

HAS_MATCHING_STATE="false"
if [[ -f terraform/terraform.tfstate ]] && grep -q "\"${PROJECT_ID}\"" terraform/terraform.tfstate 2>/dev/null; then
  HAS_MATCHING_STATE="true"
fi

echo ""
echo "========================================================"
echo "  Teardown Summary & Consent Check (No Changes Yet)"
echo "========================================================"
echo "  Target Project:   ${PROJECT_ID}"
echo "  Region:           ${REGION}"
echo "  Teardown Method:  $([[ "${HAS_MATCHING_STATE}" == "true" ]] && echo "Terraform destroy + gcloud verification" || echo "Direct gcloud cleanup (no local tfstate found for '${PROJECT_ID}')")"
echo ""
echo "  Capacity Hunter resources to be PERMANENTLY deleted:"
echo "    - GCP API Gateway:         capacity-hunter-gw, api configs & capacity-hunter-api"
echo "    - Cloud Scheduler Job:     capacity-hunter-tick (${REGION})"
echo "    - Cloud Run v2 Service:    gpu-hunter-web-mcp (${REGION})"
echo "    - Secret Manager Secrets:  capacity-hunter-* (OAuth & Email secrets)"
echo "    - Isolated Firestore DB:   gcp-capacity-hunter (does NOT touch '(default)')"
echo "    - Artifact Registry Repo:  gpu-hunter (${REGION})"
echo "    - Service Accounts:        gpu-hunter-sa, gpu-hunter-apigw-sa & gpu-hunter-scheduler-sa"
echo ""
echo "  Note: Enabled GCP APIs remain enabled so other workloads in '${PROJECT_ID}' are not disrupted."
echo "========================================================"
read -rp "Permanently delete these Capacity Hunter resources from '${PROJECT_ID}'? (y/N): " CONFIRM_DESTROY
if ! is_yes "$CONFIRM_DESTROY"; then
  echo "Aborted. No resources were deleted."
  exit 0
fi

IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gpu-hunter/gpu-hunter-web-mcp:latest"

TF_APPROVE_ARGS=(-auto-approve)
if [[ "${STEP_BY_STEP}" == "true" ]]; then
  TF_APPROVE_ARGS=()
fi

delete_capacity_hunter_gateways() {
  local gw_name gw_loc
  while IFS=$'\t' read -r gw_name gw_loc; do
    [[ -z "${gw_name}" ]] && continue
    echo "  Deleting API Gateway '${gw_name}' (${gw_loc})..."
    gcloud api-gateway gateways delete "${gw_name}" --location="${gw_loc}" --project="${PROJECT_ID}" --quiet || true
  done < <(python3 - "$(gcloud api-gateway gateways list --project="${PROJECT_ID}" --format="json" --quiet 2>/dev/null || true)" <<'PY'
import json, sys
raw = sys.argv[1].strip()
if not raw:
    sys.exit(0)
try:
    items = json.loads(raw)
except Exception:
    sys.exit(0)
if isinstance(items, dict):
    items = items.get("gateways") or []
for item in items:
    parts = str(item.get("name", "")).split("/")
    if len(parts) >= 6 and "capacity-hunter-gw" in parts[-1]:
        print(f"{parts[-1]}\t{parts[3]}")
PY
  )
}

delete_capacity_hunter_api_configs() {
  local cfg_id
  while read -r cfg_id; do
    [[ -z "${cfg_id}" ]] && continue
    echo "  Deleting API Config '${cfg_id}'..."
    gcloud api-gateway api-configs delete "${cfg_id}" --api="capacity-hunter-api" --project="${PROJECT_ID}" --quiet || true
  done < <(gcloud api-gateway api-configs list --api="capacity-hunter-api" --project="${PROJECT_ID}" --format="value(name.basename())" --quiet 2>/dev/null || true)
}

if [[ "${HAS_MATCHING_STATE}" == "true" ]] && command -v terraform >/dev/null 2>&1; then
  echo ""
  echo "[1/2] Deleting API Gateways & API Configs (so capacity-hunter-api deletes cleanly) & running Terraform destroy..."
  # Delete live gateways and all nested ApiConfigs (including any created out-of-band via gcloud) before terraform destroy
  delete_capacity_hunter_gateways
  delete_capacity_hunter_api_configs
  unset GOOGLE_OAUTH_ACCESS_TOKEN
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
  if [[ -z "${GOOGLE_OAUTH_ACCESS_TOKEN}" ]]; then
    echo "Error: Could not obtain gcloud access token. Run 'gcloud auth login' first."
    exit 1
  fi
  export GOOGLE_OAUTH_ACCESS_TOKEN
  pushd terraform >/dev/null
  terraform init -upgrade -input=false >/dev/null
  terraform state rm 'google_api_gateway_gateway.gpu_hunter[0]' >/dev/null 2>&1 || true
  terraform state rm 'google_api_gateway_api_config.gpu_hunter[0]' >/dev/null 2>&1 || true
  terraform destroy ${TF_APPROVE_ARGS[@]+"${TF_APPROVE_ARGS[@]}"} \
    -var="project_id=${PROJECT_ID}" \
    -var="region=${REGION}" \
    -var="image_uri=${IMAGE_URI}" \
    -var="access_mode=api_gateway" || true
  popd >/dev/null
fi

echo ""
echo "[2/2] Verifying & cleaning up any remaining Capacity Hunter resources via gcloud..."

# 1. API Gateway (gateways -> api-configs -> api)
delete_capacity_hunter_gateways
delete_capacity_hunter_api_configs

gcloud api-gateway apis delete "capacity-hunter-api" --project="${PROJECT_ID}" --quiet 2>/dev/null || true

# 1b. Cloud Scheduler job
gcloud scheduler jobs delete capacity-hunter-tick --location="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true

# 2. Cloud Run service
gcloud run services delete gpu-hunter-web-mcp --project="${PROJECT_ID}" --region="${REGION}" --quiet 2>/dev/null || true

# 3. Secret Manager secrets
for sec in capacity-hunter-oauth-passcode capacity-hunter-session-secret capacity-hunter-oidc-client-secret capacity-hunter-smtp-password capacity-hunter-resend-api-key capacity-hunter-sendgrid-api-key; do
  gcloud secrets delete "${sec}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
done

# 4. Isolated Firestore database
gcloud firestore databases delete --database="gcp-capacity-hunter" --project="${PROJECT_ID}" --quiet 2>/dev/null || true

# 5. Artifact Registry repository
gcloud artifacts repositories delete gpu-hunter --project="${PROJECT_ID}" --location="${REGION}" --quiet 2>/dev/null || true

# 6. Dedicated Service Accounts
gcloud iam service-accounts delete "gpu-hunter-apigw-sa@${PROJECT_ID}.iam.gserviceaccount.com" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
gcloud iam service-accounts delete "gpu-hunter-scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
gcloud iam service-accounts delete "gpu-hunter-sa@${PROJECT_ID}.iam.gserviceaccount.com" --project="${PROJECT_ID}" --quiet 2>/dev/null || true

# 7. Clean stale local Terraform state for this project
if [[ "${HAS_MATCHING_STATE}" == "true" ]]; then
  rm -f terraform/terraform.tfstate terraform/terraform.tfstate.backup
fi

echo ""
echo "========================================================"
echo "  Teardown Complete for '${PROJECT_ID}'!"
echo "========================================================"
