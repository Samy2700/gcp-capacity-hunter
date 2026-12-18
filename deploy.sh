#!/usr/bin/env bash
set -euo pipefail

ACCESS_MODE="api_gateway"
USE_SSO="false"
ROTATE_CODE="false"
SHOW_INFO="false"
STEP_BY_STEP="false"
ALLOW_CHAT_APPROVAL="true"
USERS_ARG=""
PROJECT_ARG=""
REGION_ARG=""
LIVE_ARG=""
SMTP_HOST_ARG=""
SMTP_PORT_ARG="587"
SMTP_USER_ARG=""
SMTP_PASSWORD_ARG=""
EMAIL_FROM_ARG=""
RESEND_API_KEY_ARG=""
SENDGRID_API_KEY_ARG=""
EMAIL_SETUP="false"
AUTO_APPROVE="false"
AUTO_CONNECT_PLUGIN="false"
PREBUILT_IMAGE_ARG=""
USE_PREBUILT_IMAGE="false"
TARGET_PROJECTS_ARG=""
ORG_MAX_HOURLY_ARG="0"
PEER_APPROVAL_ABOVE_ARG="0"
SHARED_VPC_SUBNET_ARG=""
DISABLE_EXTERNAL_IP_ARG="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --show-info)
      SHOW_INFO="true"
      shift
      ;;
    --rotate-code)
      ROTATE_CODE="true"
      shift
      ;;
    --project)
      if [[ $# -lt 2 ]]; then
        echo "Error: --project requires a GCP Project ID"
        exit 1
      fi
      PROJECT_ARG="$2"
      shift 2
      ;;
    --project=*)
      PROJECT_ARG="${1#*=}"
      shift
      ;;
    --region)
      if [[ $# -lt 2 ]]; then
        echo "Error: --region requires a GCP region (e.g., europe-west1)"
        exit 1
      fi
      REGION_ARG="$2"
      shift 2
      ;;
    --region=*)
      REGION_ARG="${1#*=}"
      shift
      ;;
    --users)
      if [[ $# -lt 2 ]]; then
        echo "Error: --users requires a comma-separated list of emails (e.g., --users 'alice@co.com,bob@co.com')"
        exit 1
      fi
      USERS_ARG="$2"
      shift 2
      ;;
    --users=*)
      USERS_ARG="${1#*=}"
      shift
      ;;
    --live-provisioning)
      LIVE_ARG="true"
      shift
      ;;
    --read-only)
      LIVE_ARG="false"
      shift
      ;;
    --iam)
      ACCESS_MODE="iam"
      shift
      ;;
    --direct)
      ACCESS_MODE="direct_oauth"
      shift
      ;;
    --sso)
      USE_SSO="true"
      shift
      ;;
    --web-ui-approval-only)
      ALLOW_CHAT_APPROVAL="false"
      shift
      ;;
    --step-by-step)
      STEP_BY_STEP="true"
      shift
      ;;
    --yes|-y)
      AUTO_APPROVE="true"
      shift
      ;;
    --auto-connect)
      AUTO_CONNECT_PLUGIN="true"
      shift
      ;;
    --prebuilt-image)
      USE_PREBUILT_IMAGE="true"
      if [[ $# -ge 2 && "$2" != -* ]]; then
        PREBUILT_IMAGE_ARG="$2"
        shift 2
      else
        PREBUILT_IMAGE_ARG="ghcr.io/samy2700/gcp-capacity-hunter:latest"
        shift
      fi
      ;;
    --prebuilt-image=*)
      USE_PREBUILT_IMAGE="true"
      PREBUILT_IMAGE_ARG="${1#*=}"
      shift
      ;;
    --build-from-source)
      USE_PREBUILT_IMAGE="false"
      PREBUILT_IMAGE_ARG=""
      shift
      ;;
    --target-projects)
      TARGET_PROJECTS_ARG="$2"
      shift 2
      ;;
    --target-projects=*)
      TARGET_PROJECTS_ARG="${1#*=}"
      shift
      ;;
    --org-max-hourly-usd)
      ORG_MAX_HOURLY_ARG="$2"
      shift 2
      ;;
    --org-max-hourly-usd=*)
      ORG_MAX_HOURLY_ARG="${1#*=}"
      shift
      ;;
    --peer-approval-above-usd)
      PEER_APPROVAL_ABOVE_ARG="$2"
      shift 2
      ;;
    --peer-approval-above-usd=*)
      PEER_APPROVAL_ABOVE_ARG="${1#*=}"
      shift
      ;;
    --shared-vpc-subnet)
      SHARED_VPC_SUBNET_ARG="$2"
      shift 2
      ;;
    --shared-vpc-subnet=*)
      SHARED_VPC_SUBNET_ARG="${1#*=}"
      shift
      ;;
    --disable-external-ip)
      DISABLE_EXTERNAL_IP_ARG="true"
      shift
      ;;
    --email-setup)
      EMAIL_SETUP="true"
      shift
      ;;
    --smtp-host)
      SMTP_HOST_ARG="$2"
      shift 2
      ;;
    --smtp-host=*)
      SMTP_HOST_ARG="${1#*=}"
      shift
      ;;
    --smtp-port)
      SMTP_PORT_ARG="$2"
      shift 2
      ;;
    --smtp-port=*)
      SMTP_PORT_ARG="${1#*=}"
      shift
      ;;
    --smtp-user)
      SMTP_USER_ARG="$2"
      shift 2
      ;;
    --smtp-user=*)
      SMTP_USER_ARG="${1#*=}"
      shift
      ;;
    --smtp-password)
      SMTP_PASSWORD_ARG="$2"
      shift 2
      ;;
    --smtp-password=*)
      SMTP_PASSWORD_ARG="${1#*=}"
      shift
      ;;
    --email-from)
      EMAIL_FROM_ARG="$2"
      shift 2
      ;;
    --email-from=*)
      EMAIL_FROM_ARG="${1#*=}"
      shift
      ;;
    --resend-api-key)
      RESEND_API_KEY_ARG="$2"
      shift 2
      ;;
    --resend-api-key=*)
      RESEND_API_KEY_ARG="${1#*=}"
      shift
      ;;
    --sendgrid-api-key)
      SENDGRID_API_KEY_ARG="$2"
      shift 2
      ;;
    --sendgrid-api-key=*)
      SENDGRID_API_KEY_ARG="${1#*=}"
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./deploy.sh [options]

Default (no flags):
  Deploys Private IAM Cloud Run + Governed HTTPS API Gateway + Secret Manager
  and generates a working https://.../mcp URL + Connector Access Code for Claude
  (4 simple prompts, single Pre-Flight Consent Gate).

Optional flags:
  --project ID            Pre-select target GCP Project ID (skips interactive project menu)
  --region REGION         Pre-select target GCP region (skips interactive region menu)
  --users "a@co,b@co"     Authorize one or more comma-separated team emails
  --read-only             Pre-select Strict Read-Only mode ($0 compute spend risk)
  --live-provisioning     Pre-select Live VM/Reservation provisioning mode
  --show-info             Display existing Remote MCP URL, Web UI URL & Access Code
  --rotate-code           Generate a fresh 24-character Connector Access Code
  --sso                   Configure Corporate OIDC SSO (Google Workspace / Okta / Entra)
  --web-ui-approval-only  Lock live spend approvals to Web Dashboard clicks only (disables chat approval)
  --iam                   Deploy Strict Private IAM only (zero public HTTPS endpoint)
  --direct                Deploy Direct Cloud Run OAuth 2.1 (skip API Gateway)
  --email-setup           Interactive setup for live email alerts (SMTP / Resend / SendGrid)
  --smtp-host HOST        SMTP hostname for email alerts (e.g., smtp.gmail.com)
  --smtp-port PORT        SMTP port (default: 587)
  --smtp-user USER        SMTP username
  --smtp-password PASS    SMTP password / App Password (stored in Secret Manager)
  --email-from ADDR       Sender From email address
  --resend-api-key KEY    Resend API key for HTTPS email alerts (stored in Secret Manager)
  --sendgrid-api-key KEY  SendGrid API key for HTTPS email alerts (stored in Secret Manager)
  --step-by-step          Pause for manual 'yes' confirmation on every Terraform & Cloud Build step
  --yes, -y               Auto-approve the Pre-Flight Consent Gate (for non-interactive automation)
  -h, --help              Show this help message
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1 (run './deploy.sh --help' for usage)"
      exit 1
      ;;
  esac
done

echo "========================================================"
echo "  Capacity Hunter v2.0 — GCP Installer"
echo "  Autonomous 7-Day Background GPU Hunter + MCP Server."
echo "========================================================"
echo ""

for required_cmd in gcloud python3; do
  if ! command -v "$required_cmd" >/dev/null 2>&1; then
    echo "Error: Required CLI '${required_cmd}' not found in PATH."
    exit 1
  fi
done
if [[ "${SHOW_INFO}" != "true" ]] && ! command -v terraform >/dev/null 2>&1; then
  echo "Error: Required CLI 'terraform' (>= 1.5.0) not found in PATH."
  echo "Install Terraform (or run ./deploy.sh from Google Cloud Shell, where Terraform is pre-installed)."
  exit 1
fi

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

read_secret_value() {
  local project="$1"
  local secret_id="$2"
  gcloud secrets versions access latest --secret="${secret_id}" --project="${project}" --quiet 2>/dev/null || true
}

lookup_gateway_hostname() {
  local project="$1"
  local gw_json
  gw_json="$(gcloud api-gateway gateways list --project="${project}" --format="json" --quiet 2>/dev/null || true)"
  python3 - "$gw_json" <<'PY'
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
    name = str(item.get("name", ""))
    if name.endswith("/gateways/capacity-hunter-gw") or "capacity-hunter-gw" in name.rsplit("/", 1)[-1]:
        host = str(item.get("defaultHostname", "")).strip()
        if host:
            print(host)
            break
PY
}

lookup_gateway_info() {
  local project="$1"
  local gw_json
  gw_json="$(gcloud api-gateway gateways list --project="${project}" --format="json" --quiet 2>/dev/null || true)"
  python3 - "$gw_json" <<'PY'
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
    name = str(item.get("name", ""))
    parts = name.split("/")
    if len(parts) >= 6 and (parts[-1] == "capacity-hunter-gw" or "capacity-hunter-gw" in parts[-1]):
        loc = parts[3]
        state = str(item.get("state", "")).strip()
        host = str(item.get("defaultHostname", "")).strip()
        print(f"{loc}\t{state}\t{host}")
        break
PY
}

wait_for_active_gateway() {
  local project="$1"
  local attempt gw_info gw_loc gw_state gw_host
  for attempt in $(seq 1 60); do
    gw_info="$(lookup_gateway_info "${project}")"
    [[ -z "${gw_info}" ]] && return 0
    IFS=$'\t' read -r gw_loc gw_state gw_host <<<"${gw_info}"
    if [[ "${gw_state}" == "CREATING" || "${gw_state}" == "UPDATING" ]]; then
      if [[ "${attempt}" -eq 1 || $((attempt % 4)) -eq 0 ]]; then
        echo "  Waiting for GCP API Gateway 'capacity-hunter-gw' (${gw_loc}) to finish ${gw_state}..."
      fi
      sleep 15
    else
      return 0
    fi
  done
  return 0
}

if [[ -z "${PROJECT_ARG}" || -z "${REGION_ARG}" || ( "${SHOW_INFO}" != "true" && -z "${USERS_ARG}" ) ]]; then
  echo "Detecting your GCP projects, regions, and accounts..." >&2
fi

if [[ -n "${PROJECT_ARG}" ]]; then
  PROJECT_ID="${PROJECT_ARG}"
  echo "1) Target GCP Project: ${PROJECT_ID} (--project)"
else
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
fi
if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: GCP Project ID is required."
  exit 1
fi

if [[ -n "${REGION_ARG}" ]]; then
  REGION="${REGION_ARG}"
  echo "2) GCP Region: ${REGION} (--region)"
else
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
fi

if [[ "${SHOW_INFO}" == "true" ]]; then
  CR_JSON="$(gcloud run services describe gpu-hunter-web-mcp --project="${PROJECT_ID}" --region="${REGION}" --format="json" --quiet 2>/dev/null || true)"
  if [[ -z "${CR_JSON}" ]]; then
    echo ""
    echo "No deployed 'gpu-hunter-web-mcp' service found in project '${PROJECT_ID}' (${REGION})."
    echo "Run './deploy.sh' to deploy Capacity Hunter."
    exit 1
  fi
  GW_HOST="$(lookup_gateway_hostname "${PROJECT_ID}")"
  SM_PASSCODE="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-oauth-passcode")"
  python3 - "$CR_JSON" "$GW_HOST" "$PROJECT_ID" "$REGION" "$SM_PASSCODE" <<'PY'
import json, sys

cr = json.loads(sys.argv[1])
gw_host = sys.argv[2].strip()
project_id = sys.argv[3].strip()
region = sys.argv[4].strip()
sm_passcode = sys.argv[5].strip()

cr_url = (cr.get("status") or {}).get("url", "").rstrip("/")
containers = (((cr.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or [{}]
env_list = containers[0].get("env") or []
envs = {e.get("name"): e.get("value", "") for e in env_list if e.get("name")}
secret_backed = {e.get("name") for e in env_list if e.get("valueFrom") or e.get("valueSource")}

auth_mode = envs.get("MCP_AUTH_MODE", "iam")
allowed = envs.get("MCP_ALLOWED_EMAILS", "") or envs.get("DEFAULT_USER_EMAIL", "")
passcode = sm_passcode or envs.get("MCP_OAUTH_PASSCODE", "")
oidc_client = envs.get("OIDC_CLIENT_ID", "")
oidc_issuer = envs.get("OIDC_ISSUER_URL", "")
chat_approval = envs.get("ALLOW_CHAT_APPROVAL", "true")
live_prov = envs.get("ENABLE_LIVE_PROVISIONING", "false")
public_base_env = envs.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
trusted_gw_sa = envs.get("TRUSTED_GATEWAY_SA_EMAIL", "").strip()
is_gw = bool(gw_host or public_base_env or trusted_gw_sa)
base_url = f"https://{gw_host}" if gw_host else (public_base_env or cr_url)
secret_storage = "Google Cloud Secret Manager" if ("MCP_OAUTH_PASSCODE" in secret_backed or "MCP_SESSION_SECRET" in secret_backed) else "Cloud Run env vars (legacy)"

print("")
print("========================================================")
print(f"  Capacity Hunter — Active Deployment ({project_id})")
print("========================================================")
if auth_mode == "iam":
    print("  Access Mode:          Strict Private IAM")
    print(f"  Private Cloud Run:    {cr_url}")
    print(f"  MCP Endpoint:         {cr_url}/mcp/")
    print(f"  Authorized User(s):   {allowed}")
    print(f"  Live Provisioning:    {live_prov} (chat approval: {chat_approval})")
    print(f"  Web UI Proxy Command: gcloud run services proxy gpu-hunter-web-mcp --project={project_id} --region={region} --port=8081")
else:
    profile = "api_gateway (Zero-Trust Gateway -> Private IAM Cloud Run)" if is_gw else "direct_oauth"
    print(f"  Access Mode:           {profile}")
    print(f"  Remote MCP URL:        {base_url}/mcp")
    print(f"  Web Dashboard URL:     {base_url}")
    if is_gw:
        print("  Cloud Run Backend:     gpu-hunter-web-mcp (IAM-private; always connect via API Gateway above)")
    else:
        print(f"  Cloud Run URL:         {cr_url}")
    print(f"  Authorized User(s):    {allowed}")
    print(f"  Secret Storage:        {secret_storage}")
    print(f"  Live Provisioning:     {live_prov} (chat approval: {chat_approval})")
    sched_sa = envs.get("TRUSTED_SCHEDULER_SA_EMAIL", "").strip()
    if sched_sa:
        print(f"  Background Agent:      ENABLED (Cloud Scheduler -> /internal/worker/tick every 5m)")
    smtp_h = envs.get("SMTP_HOST", "").strip()
    if "RESEND_API_KEY" in secret_backed or envs.get("RESEND_API_KEY"):
        print("  Email Alerts:          Resend HTTPS API")
    elif "SENDGRID_API_KEY" in secret_backed or envs.get("SENDGRID_API_KEY"):
        print("  Email Alerts:          SendGrid HTTPS API")
    elif smtp_h:
        print(f"  Email Alerts:          SMTP ({smtp_h}:{envs.get('SMTP_PORT', '587')})")
    else:
        print("  Email Alerts:          Firestore Inbox (run ./deploy.sh --email-setup to add SMTP/Resend/SendGrid)")
    if oidc_client:
        print(f"  Identity Verification: Corporate OIDC SSO ({oidc_issuer})")
        print(f"  OIDC Redirect URI:     {base_url}/oauth/idp/callback")
    if passcode:
        print(f"  Connector Access Code: {passcode}")
print("========================================================")
PY
  exit 0
fi

DEFAULT_USER="$(gcloud config get-value account 2>/dev/null || true)"
if [[ -n "${USERS_ARG}" ]]; then
  RAW_USER_INPUT="${USERS_ARG}"
  echo "3) Authorized user email(s): ${RAW_USER_INPUT} (--users)"
else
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

entries.append("__MANUAL__\tEnter email(s) manually (comma-separated for teams)...")
print("\n".join(entries))
PY
)"
  RAW_USER_INPUT="$(select_from_menu "3) Authorized user email(s)" "$DEFAULT_USER" "$USER_OPTIONS")"
fi

PARSED_USERS="$(python3 - "$RAW_USER_INPUT" <<'PY'
import json, sys

raw = sys.argv[1]
emails = []
seen = set()
for part in raw.replace(";", ",").split(","):
    e = part.strip().lower()
    if e.startswith("user:"):
        e = e[5:].strip()
    if e and "@" in e and e not in seen:
        seen.add(e)
        emails.append(e)

if not emails:
    sys.exit(1)

members_hcl = json.dumps([f"user:{e}" for e in emails])
print(emails[0])
print(", ".join(emails))
print(members_hcl)
PY
)" || {
  echo "Error: At least one valid authorized email address is required."
  exit 1
}

USER_EMAIL="$(printf '%s\n' "$PARSED_USERS" | sed -n '1p')"
AUTHORIZED_EMAILS_DISPLAY="$(printf '%s\n' "$PARSED_USERS" | sed -n '2p')"
AUTHORIZED_MEMBERS_HCL="$(printf '%s\n' "$PARSED_USERS" | sed -n '3p')"

if [[ "${LIVE_ARG}" == "true" ]]; then
  ENABLE_LIVE="true"
  echo "4) Live VM/Reservation provisioning: ENABLED (--live-provisioning)"
elif [[ "${LIVE_ARG}" == "false" ]]; then
  ENABLE_LIVE="false"
  echo "4) Live VM/Reservation provisioning: DISABLED (--read-only)"
else
  read -rp "4) Enable live VM/Reservation provisioning? (y/N — default N = Read-Only): " INPUT_LIVE
  if is_yes "$INPUT_LIVE"; then
    ENABLE_LIVE="true"
  else
    ENABLE_LIVE="false"
  fi
fi

if [[ "${ENABLE_LIVE}" == "true" ]]; then
  if [[ "${ALLOW_CHAT_APPROVAL}" == "true" ]]; then
    echo "   -> Mode: LIVE PROVISIONING ENABLED (requires explicit confirmation in chat or Accept in Web UI)"
  else
    echo "   -> Mode: LIVE PROVISIONING ENABLED (Web Dashboard Accept only — chat approval locked)"
  fi
else
  echo "   -> Mode: STRICT READ-ONLY (Safe default, \$0 compute spend risk)"
fi

IDENTITY_MODE="none"
OIDC_ISSUER_URL="https://accounts.google.com"
OIDC_CLIENT_ID=""
OIDC_CLIENT_SECRET=""
OIDC_ALLOWED_DOMAINS_HCL="[]"
OIDC_ALLOWED_DOMAINS_DISPLAY="(none)"
OAUTH_PASSCODE=""
OAUTH_SESSION_SECRET=""
PASSCODE_STATUS_NOTE=""

if [[ "${ACCESS_MODE}" != "iam" ]]; then
  if [[ "${USE_SSO}" == "true" ]]; then
    IDENTITY_MODE="oidc"
    EXISTING_OIDC_SECRET="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-oidc-client-secret")"
    EXISTING_OIDC_ENVS="$(python3 - "$(gcloud run services describe gpu-hunter-web-mcp --project="${PROJECT_ID}" --region="${REGION}" --format="json" --quiet 2>/dev/null || true)" <<'PY'
import json, sys
raw = sys.argv[1].strip()
if not raw:
    sys.exit(0)
try:
    cr = json.loads(raw)
except Exception:
    sys.exit(0)
containers = (((cr.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or [{}]
envs = {e.get("name"): e.get("value", "") for e in (containers[0].get("env") or []) if e.get("name")}
cid = envs.get("OIDC_CLIENT_ID", "").strip()
if cid:
    print(f"{envs.get('OIDC_ISSUER_URL', 'https://accounts.google.com')}\t{cid}\t{envs.get('OIDC_ALLOWED_DOMAINS', '')}")
PY
)"
    if [[ "${AUTO_APPROVE}" == "true" && -n "${EXISTING_OIDC_ENVS}" && -n "${EXISTING_OIDC_SECRET}" ]]; then
      IFS=$'\t' read -r OIDC_ISSUER_URL OIDC_CLIENT_ID RAW_DOMAINS <<<"${EXISTING_OIDC_ENVS}"
      OIDC_CLIENT_SECRET="${EXISTING_OIDC_SECRET}"
      if [[ -n "${RAW_DOMAINS}" ]]; then
        OIDC_ALLOWED_DOMAINS_DISPLAY="${RAW_DOMAINS}"
        OIDC_ALLOWED_DOMAINS_HCL="$(python3 - "$RAW_DOMAINS" <<'PY'
import json, sys
items = [d.strip().lower().lstrip("@") for d in sys.argv[1].split(",") if d.strip()]
print(json.dumps(items))
PY
)"
      fi
      echo "   -> Preserved existing Corporate OIDC SSO configuration from Cloud Run & Secret Manager"
    else
      echo ""
      echo "Configuring Corporate OIDC SSO (--sso):"
      read -rp "   OIDC Issuer URL [https://accounts.google.com]: " INPUT_ISSUER
      OIDC_ISSUER_URL="${INPUT_ISSUER:-https://accounts.google.com}"

      read -rp "   OIDC OAuth Client ID: " OIDC_CLIENT_ID
      if [[ -z "${OIDC_CLIENT_ID}" ]]; then
        echo "Error: OIDC OAuth Client ID is required for --sso mode."
        exit 1
      fi

      read -rsp "   OIDC OAuth Client Secret: " OIDC_CLIENT_SECRET
      echo ""
      if [[ -z "${OIDC_CLIENT_SECRET}" ]]; then
        echo "Error: OIDC OAuth Client Secret is required for --sso mode."
        exit 1
      fi

      USER_DOMAIN="${USER_EMAIL#*@}"
      DEFAULT_DOMAIN=""
      if [[ "${USER_DOMAIN}" != "gmail.com" && "${USER_DOMAIN}" != "googlemail.com" && "${USER_DOMAIN}" != "${USER_EMAIL}" ]]; then
        DEFAULT_DOMAIN="${USER_DOMAIN}"
      fi
      read -rp "   Allowed Corporate Domain(s), comma-separated [${DEFAULT_DOMAIN}]: " INPUT_DOMAINS
      RAW_DOMAINS="${INPUT_DOMAINS:-$DEFAULT_DOMAIN}"
      if [[ -n "${RAW_DOMAINS}" ]]; then
        OIDC_ALLOWED_DOMAINS_DISPLAY="${RAW_DOMAINS}"
        OIDC_ALLOWED_DOMAINS_HCL="$(python3 - "$RAW_DOMAINS" <<'PY'
import json, sys
items = [d.strip().lower().lstrip("@") for d in sys.argv[1].split(",") if d.strip()]
print(json.dumps(items))
PY
)"
      fi
    fi
    OAUTH_SESSION_SECRET="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-session-secret")"
    if [[ -z "${OAUTH_SESSION_SECRET}" || "${OAUTH_SESSION_SECRET}" == "__AUTO__" ]]; then
      OAUTH_SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
    fi
    echo "   -> Identity: Corporate OIDC SSO (${OIDC_ISSUER_URL}, domains: ${OIDC_ALLOWED_DOMAINS_DISPLAY})"
  else
    IDENTITY_MODE="passcode"
    if [[ "${ROTATE_CODE}" != "true" ]]; then
      # Prefer existing Secret Manager value; fall back to legacy Cloud Run env var on v0.5 -> v1.0 upgrade
      EXISTING_SM_CODE="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-oauth-passcode")"
      EXISTING_SM_SESS="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-session-secret")"
      if [[ "${#EXISTING_SM_CODE}" -ge 12 ]]; then
        OAUTH_PASSCODE="${EXISTING_SM_CODE}"
        if [[ -n "${EXISTING_SM_SESS}" && "${EXISTING_SM_SESS}" != "__AUTO__" ]]; then
          OAUTH_SESSION_SECRET="${EXISTING_SM_SESS}"
        fi
        PASSCODE_STATUS_NOTE="preserved existing Secret Manager access code (use --rotate-code to regenerate)"
      else
        EXISTING_CR_JSON="$(gcloud run services describe gpu-hunter-web-mcp --project="${PROJECT_ID}" --region="${REGION}" --format="json" --quiet 2>/dev/null || true)"
        if [[ -n "${EXISTING_CR_JSON}" ]]; then
          EXISTING_SECRETS="$(python3 - "$EXISTING_CR_JSON" <<'PY'
import json, sys
cr = json.loads(sys.argv[1])
containers = (((cr.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or [{}]
envs = {e.get("name"): e.get("value", "") for e in (containers[0].get("env") or []) if e.get("name")}
code = envs.get("MCP_OAUTH_PASSCODE", "").strip()
sess = envs.get("MCP_SESSION_SECRET", "").strip()
if len(code) >= 12 and code.lower() not in ("y", "n", "yes", "no"):
    print(f"{code}\t{sess}")
PY
)"
          if [[ -n "${EXISTING_SECRETS}" ]]; then
            OAUTH_PASSCODE="${EXISTING_SECRETS%%$'\t'*}"
            OAUTH_SESSION_SECRET="${EXISTING_SECRETS#*$'\t'}"
            PASSCODE_STATUS_NOTE="migrating existing access code into Secret Manager (use --rotate-code to regenerate)"
          fi
        fi
      fi
    fi

    if [[ -z "${OAUTH_PASSCODE}" ]]; then
      OAUTH_PASSCODE="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
      PASSCODE_STATUS_NOTE="auto-generated 24-char code stored in Secret Manager (printed at end of deploy)"
    fi
    if [[ -z "${OAUTH_SESSION_SECRET}" ]]; then
      OAUTH_SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
    fi
    if [[ "${ACCESS_MODE}" == "api_gateway" ]]; then
      echo "   -> HTTPS MCP Endpoint: Governed GCP API Gateway -> Private IAM Cloud Run"
    else
      echo "   -> HTTPS MCP Endpoint: Direct Cloud Run OAuth 2.1 (--direct)"
    fi
    echo "   -> Connection Auth:    OAuth 2.1 + PKCE (${PASSCODE_STATUS_NOTE})"
  fi
else
  echo "   -> Auth: STRICT PRIVATE IAM (--iam: Cloud Run private; access via connect_claude.sh or gcloud proxy)"
fi

if [[ "${EMAIL_SETUP}" == "true" ]]; then
  echo ""
  echo "Configuring Live Email Notifications (--email-setup):"
  echo "  1) SMTP (Gmail App Password / Workspace Relay / SendGrid SMTP)"
  echo "  2) Resend HTTPS API"
  echo "  3) SendGrid HTTPS API"
  read -rp "  Select email provider [1]: " EMAIL_CHOICE
  EMAIL_CHOICE="${EMAIL_CHOICE:-1}"
  if [[ "${EMAIL_CHOICE}" == "2" ]]; then
    read -rsp "  Resend API Key: " RESEND_API_KEY_ARG
    echo ""
    read -rp "  From Email Address (e.g. alerts@yourdomain.com) []: " EMAIL_FROM_ARG
  elif [[ "${EMAIL_CHOICE}" == "3" ]]; then
    read -rsp "  SendGrid API Key: " SENDGRID_API_KEY_ARG
    echo ""
    read -rp "  From Email Address (verified sender): " EMAIL_FROM_ARG
  else
    read -rp "  SMTP Host [smtp.gmail.com]: " INPUT_SMTP_HOST
    SMTP_HOST_ARG="${INPUT_SMTP_HOST:-smtp.gmail.com}"
    read -rp "  SMTP Port [587]: " INPUT_SMTP_PORT
    SMTP_PORT_ARG="${INPUT_SMTP_PORT:-587}"
    read -rp "  SMTP Username [${USER_EMAIL}]: " INPUT_SMTP_USER
    SMTP_USER_ARG="${INPUT_SMTP_USER:-$USER_EMAIL}"
    read -rsp "  SMTP Password / App Password: " SMTP_PASSWORD_ARG
    echo ""
    read -rp "  From Email Address [${SMTP_USER_ARG}]: " INPUT_EMAIL_FROM
    EMAIL_FROM_ARG="${INPUT_EMAIL_FROM:-$SMTP_USER_ARG}"
  fi
fi

# Preserve any previously configured email settings on re-deploy when not explicitly overridden
if [[ -z "${SMTP_HOST_ARG}" && -z "${RESEND_API_KEY_ARG}" && -z "${SENDGRID_API_KEY_ARG}" ]]; then
  EXISTING_SM_SMTP="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-smtp-password")"
  EXISTING_SM_RESEND="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-resend-api-key")"
  EXISTING_SM_SENDGRID="$(read_secret_value "${PROJECT_ID}" "capacity-hunter-sendgrid-api-key")"
  if [[ -n "${EXISTING_SM_SMTP}" || -n "${EXISTING_SM_RESEND}" || -n "${EXISTING_SM_SENDGRID}" ]]; then
    EXISTING_EMAIL_ENVS="$(python3 - "$(gcloud run services describe gpu-hunter-web-mcp --project="${PROJECT_ID}" --region="${REGION}" --format="json" --quiet 2>/dev/null || true)" <<'PY'
import json, sys
raw = sys.argv[1].strip()
if not raw:
    sys.exit(0)
try:
    cr = json.loads(raw)
except Exception:
    sys.exit(0)
containers = (((cr.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or [{}]
envs = {e.get("name"): e.get("value", "") for e in (containers[0].get("env") or []) if e.get("name")}
print(f"{envs.get('SMTP_HOST', '')}\t{envs.get('SMTP_PORT', '587')}\t{envs.get('SMTP_USERNAME', '')}\t{envs.get('EMAIL_FROM', '')}")
PY
)"
    if [[ -n "${EXISTING_EMAIL_ENVS}" ]]; then
      IFS=$'\t' read -r SMTP_HOST_ARG SMTP_PORT_ARG SMTP_USER_ARG EMAIL_FROM_ARG <<<"${EXISTING_EMAIL_ENVS}"
      SMTP_PORT_ARG="${SMTP_PORT_ARG:-587}"
    fi
    SMTP_PASSWORD_ARG="${EXISTING_SM_SMTP}"
    RESEND_API_KEY_ARG="${EXISTING_SM_RESEND}"
    SENDGRID_API_KEY_ARG="${EXISTING_SM_SENDGRID}"
  fi
fi

if [[ "${USE_PREBUILT_IMAGE}" == "true" ]]; then
  IMAGE_URI="${PREBUILT_IMAGE_ARG:-ghcr.io/samy2700/gcp-capacity-hunter:latest}"
else
  IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gpu-hunter/gpu-hunter-web-mcp:latest"
fi

SA_ROLES_LIST="roles/compute.viewer, roles/logging.viewer, roles/datastore.user"
if [[ "${ENABLE_LIVE}" == "true" ]]; then
  SA_ROLES_DESC="${SA_ROLES_LIST}, roles/compute.instanceAdmin.v1, roles/compute.futureReservationUser"
else
  SA_ROLES_DESC="${SA_ROLES_LIST} (Strict Read-Only)"
fi

# Calculate exact API count: 2 bootstrap + 7 core + 1 cloudscheduler + optional secretmanager + optional 3 API Gateway
API_COUNT=10
if [[ "${ACCESS_MODE}" != "iam" ]]; then
  API_COUNT=$((API_COUNT + 1))
fi
if [[ "${ACCESS_MODE}" == "api_gateway" ]]; then
  API_COUNT=$((API_COUNT + 3))
  ACCESS_DESC="Private IAM Cloud Run + Governed HTTPS API Gateway + OAuth 2.1/PKCE (${IDENTITY_MODE})"
elif [[ "${ACCESS_MODE}" == "direct_oauth" ]]; then
  ACCESS_DESC="Direct Cloud Run OAuth 2.1 + PKCE (${IDENTITY_MODE})"
else
  ACCESS_DESC="Strict Private Cloud Run IAM (roles/run.invoker granted only to ${AUTHORIZED_EMAILS_DISPLAY})"
fi

echo ""
echo "========================================================"
echo "  Pre-Flight Summary & Consent Check (No Changes Yet)"
echo "========================================================"
echo "  Target Project:     ${PROJECT_ID}"
echo "  Region:             ${REGION}"
echo "  Authorized User(s): ${AUTHORIZED_EMAILS_DISPLAY}"
echo ""
echo "  ${API_COUNT} GCP APIs to be enabled in '${PROJECT_ID}':"
echo "    - cloudresourcemanager.googleapis.com  (project & IAM policy reads)"
echo "    - serviceusage.googleapis.com          (check/enable required APIs)"
echo "    - compute.googleapis.com               (quotas, zones, reservations, Spot Advisor & Calendar Mode)"
echo "    - logging.googleapis.com               (read ZONE_RESOURCE_POOL_EXHAUSTED stockout logs)"
echo "    - firestore.googleapis.com             (isolated 'gcp-capacity-hunter' DB for hunts, proposals & OAuth)"
echo "    - run.googleapis.com                   (host Cloud Run Web UI & /mcp endpoint)"
echo "    - iam.googleapis.com                   (create least-privilege service account(s))"
echo "    - artifactregistry.googleapis.com      (store project-owned container image)"
echo "    - cloudbuild.googleapis.com            (remote container build fallback if local docker push fails)"
echo "    - cloudscheduler.googleapis.com        (5-minute autonomous background GPU hunt & provisioning sync loop)"
if [[ "${ACCESS_MODE}" != "iam" ]]; then
  echo "    - secretmanager.googleapis.com         (store OAuth secrets outside plaintext Cloud Run env vars)"
fi
if [[ "${ACCESS_MODE}" == "api_gateway" ]]; then
  echo "    - apigateway.googleapis.com            (public HTTPS front door to IAM-private Cloud Run)"
  echo "    - servicemanagement.googleapis.com     (API Gateway OpenAPI config & managed service)"
  echo "    - servicecontrol.googleapis.com        (API Gateway runtime access control)"
fi
echo ""
echo "  GCP Resources to be created/updated:"
echo "    - Artifact Registry repo:  gpu-hunter (${REGION})"
echo "    - Firestore Native DB:     gcp-capacity-hunter (isolated from '(default)')"
echo "    - Service Account:         gpu-hunter-sa@${PROJECT_ID}.iam.gserviceaccount.com"
echo "    - Service Account Roles:   ${SA_ROLES_DESC}"
if [[ "${ACCESS_MODE}" != "iam" ]]; then
  echo "    - Secret Manager Secrets:  capacity-hunter-* (per-secret roles/secretmanager.secretAccessor)"
fi
echo "    - Cloud Run v2 Service:    gpu-hunter-web-mcp"
echo "    - Background Scheduler SA: gpu-hunter-scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com (private OIDC /internal/worker/tick)"
echo "    - Cloud Scheduler Job:     capacity-hunter-tick (every 5 minutes)"
if [[ "${ACCESS_MODE}" == "api_gateway" ]]; then
  echo "    - API Gateway Invoker SA:  gpu-hunter-apigw-sa@${PROJECT_ID}.iam.gserviceaccount.com (sole gateway roles/run.invoker)"
  echo "    - GCP API Gateway:         capacity-hunter-gw (strict OpenAPI path allowlist)"
fi
echo "    - Access Mode:             ${ACCESS_DESC}"
echo "    - Chat Spend Approval:     ${ALLOW_CHAT_APPROVAL} (pass --web-ui-approval-only to lock to Web UI clicks)"
echo "    - Container Build:         Docker build & push to Artifact Registry (auto-fallback to Cloud Build in '${PROJECT_ID}' if needed)"
echo ""
if [[ "${STEP_BY_STEP}" == "true" ]]; then
  echo "  Execution Mode:    Step-by-step (--step-by-step: pauses for manual confirmation at each Terraform & Cloud Build step)"
else
  echo "  Execution Mode:    Single-gate unattended run (runs Steps 1-3 & finalization automatically after approval; ~5-10 min on first API Gateway deploy)"
  echo "                     Tip: Pass --step-by-step if you want to review and type 'yes' on every Terraform diff."
fi
echo "========================================================"
if [[ "${AUTO_APPROVE}" == "true" ]]; then
  echo "Auto-approved via --yes flag."
else
  read -rp "Do you approve enabling these ${API_COUNT} APIs, building the container, and deploying these resources into '${PROJECT_ID}'? (y/N): " CONFIRM_DEPLOY
  if ! is_yes "$CONFIRM_DEPLOY"; then
    echo "Aborted. No APIs were enabled and no resources were created."
    exit 0
  fi
fi

PUBLIC_BASE_URL=""
if [[ "${ACCESS_MODE}" == "api_gateway" ]]; then
  EXISTING_GW_HOST="$(lookup_gateway_hostname "${PROJECT_ID}")"
  if [[ -n "${EXISTING_GW_HOST}" ]]; then
    PUBLIC_BASE_URL="https://${EXISTING_GW_HOST}"
  fi
fi

build_tf_vars() {
  TF_VARS=(
    -var="project_id=${PROJECT_ID}"
    -var="region=${REGION}"
    -var="image_uri=${IMAGE_URI}"
    -var="enable_live_provisioning=${ENABLE_LIVE}"
    -var="allow_chat_approval=${ALLOW_CHAT_APPROVAL}"
    -var="use_secret_manager=true"
    -var="access_mode=${ACCESS_MODE}"
    -var="public_base_url=${PUBLIC_BASE_URL}"
    -var="oidc_issuer_url=${OIDC_ISSUER_URL}"
    -var="oidc_client_id=${OIDC_CLIENT_ID}"
    -var="oidc_client_secret=${OIDC_CLIENT_SECRET}"
    -var="oidc_allowed_domains=${OIDC_ALLOWED_DOMAINS_HCL}"
    -var="oauth_session_secret=${OAUTH_SESSION_SECRET}"
    -var="oauth_passcode=${OAUTH_PASSCODE}"
    -var="default_user_email=${USER_EMAIL}"
    -var="authorized_members=${AUTHORIZED_MEMBERS_HCL}"
    -var="enable_background_scheduler=true"
    -var="smtp_host=${SMTP_HOST_ARG}"
    -var="smtp_port=${SMTP_PORT_ARG}"
    -var="smtp_username=${SMTP_USER_ARG}"
    -var="smtp_password=${SMTP_PASSWORD_ARG}"
    -var="email_from=${EMAIL_FROM_ARG}"
    -var="resend_api_key=${RESEND_API_KEY_ARG}"
    -var="sendgrid_api_key=${SENDGRID_API_KEY_ARG}"
    -var="allowed_target_projects=${TARGET_PROJECTS_ARG}"
    -var="org_max_hourly_usd=${ORG_MAX_HOURLY_ARG}"
    -var="require_peer_approval_above_usd=${PEER_APPROVAL_ABOVE_ARG}"
    -var="shared_vpc_subnet=${SHARED_VPC_SUBNET_ARG}"
    -var="disable_external_ip=${DISABLE_EXTERNAL_IP_ARG}"
  )
}
build_tf_vars

TF_APPROVE_ARGS=(-auto-approve)
if [[ "${STEP_BY_STEP}" == "true" ]]; then
  TF_APPROVE_ARGS=()
fi

refresh_gcp_token() {
  unset GOOGLE_OAUTH_ACCESS_TOKEN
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

sync_api_gateway_tf_state() {
  if [[ "${ACCESS_MODE}" != "api_gateway" ]]; then
    return 0
  fi
  tf_import_if_missing \
    "google_api_gateway_api.gpu_hunter[0]" \
    "projects/${PROJECT_ID}/locations/global/apis/capacity-hunter-api"

  local gw_info gw_loc gw_state gw_host
  gw_info="$(lookup_gateway_info "${PROJECT_ID}")"
  if [[ -n "${gw_info}" ]]; then
    IFS=$'\t' read -r gw_loc gw_state gw_host <<<"${gw_info}"
    if [[ "${gw_state}" == "CREATING" || "${gw_state}" == "UPDATING" ]]; then
      wait_for_active_gateway "${PROJECT_ID}"
      gw_info="$(lookup_gateway_info "${PROJECT_ID}")"
      IFS=$'\t' read -r gw_loc gw_state gw_host <<<"${gw_info}"
    fi
    if [[ "${gw_state}" == "ACTIVE" && -n "${gw_loc}" ]]; then
      # If an earlier mid-poll 401 left a healthy ACTIVE gateway tainted, untaint it to avoid a 10-min recreate
      terraform untaint 'google_api_gateway_gateway.gpu_hunter[0]' >/dev/null 2>&1 || true
      tf_import_if_missing \
        "google_api_gateway_gateway.gpu_hunter[0]" \
        "projects/${PROJECT_ID}/locations/${gw_loc}/gateways/capacity-hunter-gw"
    fi
  fi
}

run_terraform_apply_with_token_retry() {
  local attempt tf_err tf_rc
  for attempt in 1 2 3; do
    tf_err="$(mktemp /tmp/capacity-hunter-tf-err.XXXXXX.log)"
    set +e
    terraform apply "$@" 2>"${tf_err}"
    tf_rc=$?
    set -e

    if [[ -s "${tf_err}" ]]; then
      cat "${tf_err}" >&2
    fi

    if [[ "${tf_rc}" -eq 0 ]]; then
      rm -f "${tf_err}"
      return 0
    fi

    if [[ "${attempt}" -lt 3 ]] && grep -qiE "Error 401|ACCESS_TOKEN_TYPE_UNSUPPORTED|ACCESS_TOKEN_EXPIRED|invalid authentication credentials|Invalid Credentials|oauth2/google: invalid token" "${tf_err}"; then
      rm -f "${tf_err}"
      echo ""
      echo "OAuth access token expired mid-apply (common during 5-10 min API Gateway creation)."
      echo "Refreshing credentials and resuming automatically (retry ${attempt}/2)..."
      if [[ "${ACCESS_MODE}" == "api_gateway" ]]; then
        wait_for_active_gateway "${PROJECT_ID}"
      fi
      refresh_gcp_token
      sync_api_gateway_tf_state
      continue
    fi

    rm -f "${tf_err}"
    return "${tf_rc}"
  done
  return 1
}

wait_for_artifact_registry() {
  local attempt
  for attempt in 1 2 3 4 5 6; do
    if gcloud artifacts repositories describe gpu-hunter \
      --project="${PROJECT_ID}" \
      --location="${REGION}" >/dev/null 2>&1; then
      return 0
    fi
    if [[ "${attempt}" -eq 1 ]]; then
      echo "Waiting for Artifact Registry repository 'gpu-hunter' in '${REGION}' to propagate..."
    fi
    sleep 3
  done
  echo ""
  echo "Error: Artifact Registry repository 'gpu-hunter' was not found in '${PROJECT_ID}' (${REGION}) after Step 1."
  echo "Step 1 Terraform apply may have been cancelled or did not create the repository."
  echo "Aborting before Step 2 to avoid a guaranteed Docker / Cloud Build push failure."
  return 1
}

run_cloud_build_with_consent() {
  if [[ "${STEP_BY_STEP}" == "true" ]]; then
    read -rp "Submit container build to Cloud Build inside '${PROJECT_ID}'? (y/N): " CONFIRM_CLOUDBUILD
    if ! is_yes "$CONFIRM_CLOUDBUILD"; then
      echo "Aborted Cloud Build. Build & push '${IMAGE_URI}' manually, then re-run ./deploy.sh."
      exit 1
    fi
  else
    echo "Falling back to Cloud Build inside '${PROJECT_ID}' (already approved in Pre-Flight)..."
  fi

  local CB_CFG CB_ERR CB_RC
  CB_CFG="$(mktemp /tmp/capacity-hunter-cloudbuild.XXXXXX.yaml)"
  CB_ERR="$(mktemp /tmp/capacity-hunter-cb-err.XXXXXX.log)"

  cat > "${CB_CFG}" <<'EOF'
steps:
  - name: 'gcr.io/cloud-builders/docker'
    args: ['build', '-t', '${_IMAGE_URI}', '.']
images:
  - '${_IMAGE_URI}'
options:
  logging: CLOUD_LOGGING_ONLY
EOF

  echo "Submitting Cloud Build in '${REGION}' (logs stored in Cloud Logging; VPC-SC compatible)..."
  set +e
  gcloud builds submit \
    --project "${PROJECT_ID}" \
    --region "${REGION}" \
    --default-buckets-behavior=regional-user-owned-bucket \
    --config "${CB_CFG}" \
    --substitutions="_IMAGE_URI=${IMAGE_URI}" \
    --suppress-logs \
    . 2> >(tee "${CB_ERR}" >&2)
  CB_RC=$?
  set -e

  if [[ "${CB_RC}" -ne 0 ]] && grep -qiE "INVALID_ARGUMENT|unsupported|not supported|unrecognized arguments|location" "${CB_ERR}"; then
    echo "Regional Cloud Build (${REGION}) unavailable or unsupported by current gcloud/region; retrying via global Cloud Build (CLOUD_LOGGING_ONLY)..."
    set +e
    gcloud builds submit \
      --project "${PROJECT_ID}" \
      --config "${CB_CFG}" \
      --substitutions="_IMAGE_URI=${IMAGE_URI}" \
      --suppress-logs \
      .
    CB_RC=$?
    set -e
  fi

  rm -f "${CB_CFG}" "${CB_ERR}"
  if [[ "${CB_RC}" -ne 0 ]]; then
    exit "${CB_RC}"
  fi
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
terraform apply ${TF_APPROVE_ARGS[@]+"${TF_APPROVE_ARGS[@]}"} \
  -target=google_project_service.apis \
  -target=google_artifact_registry_repository.gpu_hunter_repo \
  "${TF_VARS[@]}"
popd >/dev/null

echo ""
if [[ "${USE_PREBUILT_IMAGE}" == "true" ]]; then
  echo "[Step 2/3] Using pre-built container image (${IMAGE_URI}) — skipping Docker build & Cloud Build!"
else
  echo "[Step 2/3] Building & pushing container image inside your project..."
  wait_for_artifact_registry
  if command -v docker >/dev/null 2>&1; then
    gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet
    if docker build -t "${IMAGE_URI}" .; then
      if ! docker push "${IMAGE_URI}"; then
        echo ""
        echo "Initial docker push failed; waiting 5s for Artifact Registry propagation and retrying once..."
        sleep 5
        if ! docker push "${IMAGE_URI}"; then
          echo ""
          echo "Local docker push failed (this can happen in Cloud Shell)."
          run_cloud_build_with_consent
        fi
      fi
    else
      echo ""
      echo "Local docker build failed; switching to remote build..."
      run_cloud_build_with_consent
    fi
  else
    echo "Local docker CLI not found."
    run_cloud_build_with_consent
  fi
fi

echo ""
echo "[Step 3/3] Deploying Firestore, Secret Manager, Service Accounts, Cloud Run & HTTPS API Gateway..."
if [[ "${ACCESS_MODE}" == "api_gateway" && -z "${PUBLIC_BASE_URL}" ]]; then
  echo "   (Note: First-time GCP API Gateway creation typically takes 5-10 minutes.)"
fi
refresh_gcp_token
pushd terraform >/dev/null
tf_import_if_missing \
  "google_firestore_database.default" \
  "projects/${PROJECT_ID}/databases/gcp-capacity-hunter"
tf_import_if_missing \
  "google_service_account.gpu_hunter_sa" \
  "projects/${PROJECT_ID}/serviceAccounts/gpu-hunter-sa@${PROJECT_ID}.iam.gserviceaccount.com"
tf_import_if_missing \
  "google_service_account.scheduler_sa[0]" \
  "projects/${PROJECT_ID}/serviceAccounts/gpu-hunter-scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com"
tf_import_if_missing \
  "google_cloud_scheduler_job.background_hunter_tick[0]" \
  "projects/${PROJECT_ID}/locations/${REGION}/jobs/capacity-hunter-tick"
tf_import_if_missing \
  "google_cloud_run_v2_service.gpu_hunter" \
  "projects/${PROJECT_ID}/locations/${REGION}/services/gpu-hunter-web-mcp"
if [[ "${ACCESS_MODE}" != "iam" ]]; then
  tf_import_if_missing \
    "google_secret_manager_secret.oauth_session_secret[0]" \
    "projects/${PROJECT_ID}/secrets/capacity-hunter-session-secret"
  if [[ "${USE_SSO}" == "true" ]]; then
    tf_import_if_missing \
      "google_secret_manager_secret.oidc_client_secret[0]" \
      "projects/${PROJECT_ID}/secrets/capacity-hunter-oidc-client-secret"
  else
    tf_import_if_missing \
      "google_secret_manager_secret.oauth_passcode[0]" \
      "projects/${PROJECT_ID}/secrets/capacity-hunter-oauth-passcode"
  fi
fi
if [[ "${ACCESS_MODE}" == "api_gateway" ]]; then
  tf_import_if_missing \
    "google_service_account.apigw_sa[0]" \
    "projects/${PROJECT_ID}/serviceAccounts/gpu-hunter-apigw-sa@${PROJECT_ID}.iam.gserviceaccount.com"
  sync_api_gateway_tf_state
fi
# Apply SA IAM role changes first so toggling roles (e.g. v0.5 -> v1.0) never collides with API Gateway create_before_destroy
if terraform state list 2>/dev/null | grep -q '^google_project_iam_member\.sa_roles'; then
  run_terraform_apply_with_token_retry ${TF_APPROVE_ARGS[@]+"${TF_APPROVE_ARGS[@]}"} \
    -target=google_project_iam_member.sa_roles \
    "${TF_VARS[@]}"
fi
if ! run_terraform_apply_with_token_retry ${TF_APPROVE_ARGS[@]+"${TF_APPROVE_ARGS[@]}"} "${TF_VARS[@]}"; then
  popd >/dev/null
  if [[ "${ACCESS_MODE}" == "direct_oauth" ]]; then
    echo ""
    echo "Tip: Direct Cloud Run public access was blocked by an organization policy."
    echo "Re-run './deploy.sh' (without --direct) to deploy via GCP API Gateway with IAM-private Cloud Run."
  fi
  exit 1
fi

CLOUD_RUN_URL="$(terraform output -raw cloud_run_url)"
API_GATEWAY_URL="$(terraform output -raw api_gateway_url)"
CONNECTOR_URL="$(terraform output -raw connector_url)"
OIDC_REDIRECT_URI="$(terraform output -raw oidc_redirect_uri)"

# On first API Gateway deploy, sync PUBLIC_BASE_URL into Cloud Run so OAuth metadata advertises the Gateway URL
if [[ "${ACCESS_MODE}" == "api_gateway" && -n "${API_GATEWAY_URL}" && "${PUBLIC_BASE_URL}" != "${API_GATEWAY_URL}" ]]; then
  echo ""
  if [[ "${STEP_BY_STEP}" == "true" ]]; then
    echo "[Finalizing] Linking OAuth discovery URL (${API_GATEWAY_URL}) to Cloud Run (type 'yes' to confirm)..."
  else
    echo "[Finalizing] Linking OAuth discovery URL (${API_GATEWAY_URL}) to Cloud Run..."
  fi
  PUBLIC_BASE_URL="${API_GATEWAY_URL}"
  build_tf_vars
  refresh_gcp_token
  run_terraform_apply_with_token_retry ${TF_APPROVE_ARGS[@]+"${TF_APPROVE_ARGS[@]}"} -target=google_cloud_run_v2_service.gpu_hunter "${TF_VARS[@]}"
fi
popd >/dev/null

echo ""
echo "========================================================"
echo "  Deployment Complete! (Capacity Hunter v2.0)"
echo "========================================================"
if [[ "${ACCESS_MODE}" == "api_gateway" || "${ACCESS_MODE}" == "direct_oauth" ]]; then
  WEB_URL="${API_GATEWAY_URL:-$CLOUD_RUN_URL}"
  echo "  Remote MCP URL:        ${CONNECTOR_URL}"
  echo "  Web Dashboard URL:     ${WEB_URL}"
  echo "  Authorized User(s):    ${AUTHORIZED_EMAILS_DISPLAY}"
  echo "  Secret Storage:        Google Cloud Secret Manager"
  if [[ "${IDENTITY_MODE}" == "oidc" ]]; then
    echo "  Identity Provider:     Corporate OIDC SSO (${OIDC_ISSUER_URL})"
    echo "  OIDC Redirect URI:     ${OIDC_REDIRECT_URI}"
    echo ""
    echo "  -> One-Time SSO Step: Add '${OIDC_REDIRECT_URI}' to your OAuth Client's Authorized Redirect URIs."
  else
    echo "  Connector Access Code: ${OAUTH_PASSCODE}"
  fi
  echo ""
  echo "  -> Connect to Claude (claude.ai Web, Chromebook, Desktop & Mobile):"
  echo "     1. Open Claude -> Customize (or Settings) -> Connectors -> Add custom connector"
  echo "     2. Name: Capacity Hunter"
  echo "     3. Remote MCP Server URL: ${CONNECTOR_URL}"
  echo "     4. Leave OAuth Client ID/Secret blank -> click Add -> click Connect"
  if [[ "${IDENTITY_MODE}" == "oidc" ]]; then
    echo "     5. In the popup, click 'Sign in with Google' to verify your corporate account."
  else
    echo "     5. In the popup, enter your authorized email + the Connector Access Code above."
  fi
  echo ""
  echo "  -> Connect to Google Antigravity (Plugin):"
  echo "     Ask Antigravity: 'Connect Capacity Hunter to ${WEB_URL} with my email and access code'"
  echo "     (Or pass --auto-connect to ./deploy.sh to link the Antigravity plugin automatically.)"
  echo ""
  echo "  -> Forgot your URL or Access Code later? Run: ./deploy.sh --show-info"
else
  echo "  Access Mode:       Strict Private IAM (Zero public endpoint)"
  echo "  Web UI (private):  ${CLOUD_RUN_URL}"
  echo "  MCP Endpoint:      ${CLOUD_RUN_URL}/mcp/"
  echo ""
  echo "  -> Open the Web UI securely in Chrome:"
  echo "     gcloud run services proxy gpu-hunter-web-mcp --project=${PROJECT_ID} --region=${REGION} --port=8081"
  echo "     Then open http://127.0.0.1:8081 in Chrome."
  echo ""
  echo "  -> Connect Claude Desktop via gcloud IAM:"
  echo "     ./connect_claude.sh ${CLOUD_RUN_URL}"
fi
echo "========================================================"

if [[ "${AUTO_CONNECT_PLUGIN}" == "true" ]]; then
  CFG_DIR="${CAPACITY_HUNTER_CONFIG_DIR:-${HOME}/.config/capacity-hunter}"
  mkdir -p "${CFG_DIR}"
  PRIMARY_OWNER="${AUTHORIZED_EMAILS_DISPLAY%%,*}"
  PRIMARY_OWNER="$(echo "${PRIMARY_OWNER}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
  CONNECT_BASE_URL="${API_GATEWAY_URL:-$CLOUD_RUN_URL}"
  CONNECT_AUTH_TYPE="passcode"
  if [[ "${ACCESS_MODE}" == "iam" ]]; then
    CONNECT_AUTH_TYPE="iam"
  fi
  python3 - "${CFG_DIR}/cloud_connection.json" "${CONNECT_BASE_URL}" "${CONNECT_AUTH_TYPE}" "${PRIMARY_OWNER}" "${OAUTH_PASSCODE:-}" "${PROJECT_ID}" <<'PY'
import json, os, pathlib, sys
cfg_path, base_url, auth_type, owner, code, proj = sys.argv[1:7]
payload = {
    "base_url": base_url.rstrip("/"),
    "auth_type": auth_type,
    "owner_email": owner,
    "access_code": code if auth_type == "passcode" else "",
    "project_id": proj,
    "session_cookie": "",
}
p = pathlib.Path(cfg_path)
p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
try:
    os.chmod(p, 0o600)
except OSError:
    pass
print(f"Auto-connected Antigravity Plugin -> {p} ({payload['base_url']})")
PY
fi
