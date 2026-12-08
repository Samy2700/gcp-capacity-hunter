#!/usr/bin/env bash
set -euo pipefail

echo "========================================================"
echo "  Capacity Hunter — GCP Installer"
echo "  100% inside your GCP project. Zero external data flow."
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

  # Non-interactive / piped fallback (stdout is a pipe inside $(), so test stdin + /dev/tty)
  if ! [[ -t 0 ]] || ! (: </dev/tty) 2>/dev/null; then
    local raw_input=""
    read -rp "${prompt} [${default_val}]: " raw_input
    printf '%s' "${raw_input:-$default_val}"
    return
  fi

  # If there are no options besides manual, prompt directly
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

echo "Detecting your GCP projects, regions, and accounts..." >&2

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
    label = pid
    if name and name != pid:
        label = f"{pid} ({name})"
    if tag:
        label = f"{label}  [{tag}]"
    entries.append(f"{pid}\t{label}")

parsed = []
for line in raw.splitlines():
    if not line.strip():
        continue
    parts = line.split("\t", 1)
    pid = parts[0].strip()
    pname = parts[1].strip() if len(parts) > 1 else ""
    parsed.append((pid, pname))

if default_p:
    match_name = next((n for p, n in parsed if p == default_p), "")
    add_entry(default_p, match_name, "current")

for pid, pname in parsed:
    add_entry(pid, pname)

entries.append("__MANUAL__\tEnter project ID manually...")
print("\n".join(entries))
PY
)"

PROJECT_ID="$(select_from_menu "1) Target GCP Project" "$DEFAULT_PROJECT" "$PROJECT_OPTIONS")"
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

DEFAULT_USER="$(gcloud config get-value account 2>/dev/null || true)"
RAW_ACCOUNTS="$(gcloud auth list --format="value(account,status)" 2>/dev/null || true)"
USER_OPTIONS="$(python3 - "$DEFAULT_USER" "$RAW_ACCOUNTS" <<'PY'
import sys

default_u = sys.argv[1].strip()
raw = sys.argv[2]
entries = []
seen = set()

def add_acct(email: str, tag: str = "") -> None:
    if not email or email in seen:
        return
    seen.add(email)
    label = f"{email}  [{tag}]" if tag else email
    entries.append(f"{email}\t{label}")

parsed = []
for line in raw.splitlines():
    if not line.strip():
        continue
    parts = line.split("\t", 1)
    acct = parts[0].strip()
    status = parts[1].strip() if len(parts) > 1 else ""
    parsed.append((acct, status))

for acct, status in parsed:
    if status == "ACTIVE" or (default_u and acct == default_u):
        add_acct(acct, "active")

if default_u:
    add_acct(default_u, "active")

for acct, _ in parsed:
    add_acct(acct)

entries.append("__MANUAL__\tEnter email manually...")
print("\n".join(entries))
PY
)"

USER_EMAIL="$(select_from_menu "3) Authorized user email" "$DEFAULT_USER" "$USER_OPTIONS")"
if [[ -z "$USER_EMAIL" ]]; then
  echo "Error: Authorized user email is required."
  exit 1
fi

read -rp "4) Enable live VM/Reservation provisioning? (y/N — default N = Read-Only): " INPUT_LIVE
if is_yes "$INPUT_LIVE"; then
  ENABLE_LIVE="true"
  echo "   -> Mode: LIVE PROVISIONING ENABLED (requires Accept in UI before spending)"
else
  ENABLE_LIVE="false"
  echo "   -> Mode: STRICT READ-ONLY (Safe default, \$0 compute spend risk)"
fi

read -rp "5) Enable claude.ai Web/Desktop/Mobile Custom Connector (OAuth 2.1)? (y/N — default N = Strict Private IAM): " INPUT_CONNECTOR
OAUTH_PASSCODE=""
if is_yes "$INPUT_CONNECTOR"; then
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

if [[ "${ENABLE_LIVE}" == "true" ]]; then
  SA_ROLES_DESC="roles/compute.viewer, roles/logging.viewer, roles/datastore.user, roles/aiplatform.user, roles/compute.instanceAdmin.v1"
else
  SA_ROLES_DESC="roles/compute.viewer, roles/logging.viewer, roles/datastore.user, roles/aiplatform.user (Strict Read-Only)"
fi

if [[ "${ENABLE_CONNECTOR}" == "true" ]]; then
  ACCESS_DESC="OAuth 2.1 + PKCE public HTTPS endpoint (invoker_iam_disabled=true; restricted to ${USER_EMAIL} + passcode)"
else
  ACCESS_DESC="Strict Private Cloud Run IAM (roles/run.invoker granted only to user:${USER_EMAIL})"
fi

echo ""
echo "========================================================"
echo "  Pre-Flight Summary & Consent Check (No Changes Yet)"
echo "========================================================"
echo "  Target Project:    ${PROJECT_ID}"
echo "  Region:            ${REGION}"
echo "  Authorized User:   ${USER_EMAIL}"
echo ""
echo "  10 GCP APIs to be enabled in '${PROJECT_ID}':"
echo "    - cloudresourcemanager.googleapis.com  (project & IAM policy reads)"
echo "    - serviceusage.googleapis.com          (check/enable required APIs)"
echo "    - compute.googleapis.com               (inspect GPU zones, quotas, reservations)"
echo "    - logging.googleapis.com               (read ZONE_RESOURCE_POOL_EXHAUSTED logs)"
echo "    - firestore.googleapis.com             (isolated 'gpu-hunter' DB for hunts & approvals)"
echo "    - aiplatform.googleapis.com            (Vertex AI Claude chat in Web UI Tab 2)"
echo "    - run.googleapis.com                   (host Cloud Run Web UI & /mcp endpoint)"
echo "    - iam.googleapis.com                   (create least-privilege gpu-hunter-sa)"
echo "    - artifactregistry.googleapis.com      (store project-owned container image)"
echo "    - cloudbuild.googleapis.com            (optional remote container build if needed)"
echo ""
echo "  GCP Resources to be created/updated:"
echo "    - Artifact Registry repo:  gpu-hunter (${REGION})"
echo "    - Firestore Native DB:     gpu-hunter (isolated from '(default)')"
echo "    - Service Account:         gpu-hunter-sa@${PROJECT_ID}.iam.gserviceaccount.com"
echo "    - Service Account Roles:   ${SA_ROLES_DESC}"
echo "    - Cloud Run v2 Service:    gpu-hunter-web-mcp"
echo "    - Access Mode:             ${ACCESS_DESC}"
echo ""
echo "  Note: Terraform will also show its exact diff and ask you to type 'yes' before applying."
echo "========================================================"
read -rp "Do you approve enabling these 10 APIs and deploying these resources into '${PROJECT_ID}'? (y/N): " CONFIRM_DEPLOY
if ! is_yes "$CONFIRM_DEPLOY"; then
  echo "Aborted. No APIs were enabled and no resources were created."
  exit 0
fi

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

run_cloud_build_with_consent() {
  read -rp "Submit container build to Cloud Build inside '${PROJECT_ID}'? (y/N): " CONFIRM_CLOUDBUILD
  if ! is_yes "$CONFIRM_CLOUDBUILD"; then
    echo "Aborted Cloud Build. Build & push '${IMAGE_URI}' manually, then re-run ./deploy.sh."
    exit 1
  fi
  gcloud builds submit --project "${PROJECT_ID}" --tag "${IMAGE_URI}" .
}

echo ""
echo "[Step 1/3] Enabling bootstrap APIs & creating Artifact Registry in ${PROJECT_ID}..."
gcloud services enable cloudresourcemanager.googleapis.com serviceusage.googleapis.com --project="${PROJECT_ID}"
refresh_gcp_token
pushd terraform >/dev/null
terraform init -upgrade >/dev/null
tf_import_if_missing \
  "google_artifact_registry_repository.gpu_hunter_repo" \
  "projects/${PROJECT_ID}/locations/${REGION}/repositories/gpu-hunter"
terraform apply \
  -target=google_project_service.apis \
  -target=google_artifact_registry_repository.gpu_hunter_repo \
  "${TF_VARS[@]}"
popd >/dev/null

echo ""
echo "[Step 2/3] Building & pushing container image inside your project..."
if command -v docker >/dev/null 2>&1; then
  gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet
  if ! (docker build -t "${IMAGE_URI}" . && docker push "${IMAGE_URI}"); then
    echo ""
    echo "Local docker push failed (this can happen in Cloud Shell)."
    run_cloud_build_with_consent
  fi
else
  echo "Local docker CLI not found."
  run_cloud_build_with_consent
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
if ! terraform apply "${TF_VARS[@]}"; then
  popd >/dev/null
  if [[ "${ENABLE_CONNECTOR}" == "true" ]]; then
    echo ""
    echo "Tip: If Terraform failed disabling the Cloud Run Invoker IAM check due to an organization policy"
    echo "(constraints/run.managed.requireInvokerIam), re-run ./deploy.sh and answer 'N' to step 5 for"
    echo "Strict Private IAM mode, or deploy to a project without that restriction."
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
