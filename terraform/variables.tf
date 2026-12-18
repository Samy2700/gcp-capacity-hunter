variable "project_id" {
  description = "Customer GCP Project ID where Capacity Hunter will be deployed."
  type        = string
}

variable "region" {
  description = "GCP region for Cloud Run and Artifact Registry."
  type        = string
  default     = "europe-west1"
}

variable "api_gateway_region" {
  description = "Optional override region for GCP API Gateway (auto-selects matching or nearest supported region if empty)."
  type        = string
  default     = ""
}

variable "firestore_location" {
  description = "Firestore Native database location (e.g., eur3, nam5, us-central1)."
  type        = string
  default     = "eur3"
}

variable "firestore_database_id" {
  description = "Firestore database ID."
  type        = string
  default     = "gcp-capacity-hunter"
}

variable "image_uri" {
  description = "Container image URI for gpu-hunter-web-mcp."
  type        = string
}

variable "authorized_members" {
  description = "List of IAM members allowed to invoke the private Cloud Run service and authenticate (e.g., ['user:alice@company.com', 'user:bob@company.com'])."
  type        = list(string)
  default     = []
}

variable "enable_live_provisioning" {
  description = "If true, grants roles/compute.instanceAdmin.v1 and roles/compute.futureReservationUser to gpu-hunter-sa so approved proposals can create/delete live VMs and Reservations and probe Calendar Mode."
  type        = bool
  default     = false
}

variable "allow_chat_approval" {
  description = "If true (default), users may approve proposals in AI chat by confirming the exact resource name & cost. Set to false to require clicking Accept strictly in the Web Dashboard."
  type        = bool
  default     = true
}

variable "use_secret_manager" {
  description = "Store OAuth secrets (Connector Access Code, session secret, OIDC client secret) in Google Cloud Secret Manager instead of plaintext Cloud Run env vars."
  type        = bool
  default     = true
}

variable "enable_passcode_auth" {
  description = "Optional explicit toggle for Connector Access Code authentication. When null (default), enabled automatically if oidc_client_id is empty."
  type        = bool
  default     = null
}

variable "access_mode" {
  description = "Access & compliance profile: 'iam' (Strict Private IAM only), 'api_gateway' (Enterprise Zero-Trust: Private IAM Cloud Run behind GCP API Gateway — compliant with run.managed.requireInvokerIam), or 'direct_oauth' (Direct Cloud Run OAuth 2.1)."
  type        = string
  default     = "iam"

  validation {
    condition     = contains(["iam", "api_gateway", "direct_oauth"], var.access_mode)
    error_message = "access_mode must be one of: 'iam', 'api_gateway', 'direct_oauth'."
  }
}

variable "cloud_run_ingress" {
  description = "Cloud Run ingress setting: 'INGRESS_TRAFFIC_ALL' (required for GCP API Gateway or direct_oauth), 'INGRESS_TRAFFIC_INTERNAL_ONLY' (strict zero-public-IP VPC-only in 'iam' mode), or 'INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER' (behind a corporate Load Balancer)."
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"

  validation {
    condition = contains([
      "INGRESS_TRAFFIC_ALL",
      "INGRESS_TRAFFIC_INTERNAL_ONLY",
      "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER",
    ], var.cloud_run_ingress)
    error_message = "cloud_run_ingress must be INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_ONLY, or INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER."
  }
}

variable "enable_claude_ai_connector" {
  description = "Legacy flag preserved for backwards compatibility. When true and access_mode is 'iam', activates 'direct_oauth'."
  type        = bool
  default     = false
}

variable "public_base_url" {
  description = "External HTTPS base URL advertised in OAuth metadata (set automatically to https://<gateway-host> when using api_gateway)."
  type        = string
  default     = ""
}

variable "oidc_issuer_url" {
  description = "Upstream Corporate OIDC Issuer URL (e.g., https://accounts.google.com, Okta, or Microsoft Entra ID)."
  type        = string
  default     = "https://accounts.google.com"
}

variable "oidc_client_id" {
  description = "Upstream Corporate OIDC OAuth 2.0 Client ID (enables 'Sign in with Google' / Corporate SSO with MFA)."
  type        = string
  default     = ""
}

variable "oidc_client_secret" {
  description = "Upstream Corporate OIDC OAuth 2.0 Client Secret."
  type        = string
  default     = ""
  sensitive   = true
}

variable "oidc_allowed_domains" {
  description = "List of permitted corporate email / Google Workspace domains (e.g., ['company.com'])."
  type        = list(string)
  default     = []
}

variable "oauth_session_secret" {
  description = "Dedicated HMAC signing secret for CSRF tokens and Web UI session cookies."
  type        = string
  default     = ""
  sensitive   = true
}

variable "oauth_passcode" {
  description = "Optional fallback shared access code for standalone demos when Corporate OIDC SSO is not configured."
  type        = string
  default     = ""
  sensitive   = true
}

variable "default_user_email" {
  description = "Optional default/prefill user email for local proxy fallback or login form."
  type        = string
  default     = ""
}

variable "enable_background_scheduler" {
  description = "Deploy a GCP Cloud Scheduler job + dedicated IAM service account to run autonomous background GPU hunts every 5 minutes."
  type        = bool
  default     = true
}

variable "background_tick_schedule" {
  description = "Cron schedule for the Cloud Scheduler background hunt tick (default: every 5 minutes)."
  type        = string
  default     = "*/5 * * * *"
}

variable "smtp_host" {
  description = "Optional SMTP server hostname for live email notifications (e.g., smtp.gmail.com)."
  type        = string
  default     = ""
}

variable "smtp_port" {
  description = "Optional SMTP server port (default: 587 for STARTTLS)."
  type        = number
  default     = 587
}

variable "smtp_username" {
  description = "Optional SMTP login username."
  type        = string
  default     = ""
}

variable "smtp_password" {
  description = "Optional SMTP password or Gmail App Password (stored in Secret Manager when use_secret_manager=true)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "email_from" {
  description = "Optional From email address for outgoing Capacity Hunter email alerts."
  type        = string
  default     = ""
}

variable "resend_api_key" {
  description = "Optional Resend API key for HTTPS email delivery (stored in Secret Manager when use_secret_manager=true)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "sendgrid_api_key" {
  description = "Optional SendGrid API key for HTTPS email delivery (stored in Secret Manager when use_secret_manager=true)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "enable_vertex_ai_escalation" {
  description = "Enable Vertex AI (Gemini Flash) escalation reasoning in the 7-day background worker when hunts hit quota=0 or prolonged stockouts."
  type        = bool
  default     = true
}

variable "vertex_ai_location" {
  description = "Optional Vertex AI region override (defaults to var.region)."
  type        = string
  default     = ""
}

variable "vertex_ai_model" {
  description = "Vertex AI Gemini model used for background escalation pivot advisories."
  type        = string
  default     = "gemini-2.5-flash"
}

variable "allowed_target_projects" {
  description = "Optional comma-separated GCP project IDs to probe in parallel for multi-project hunting (gpu-hunter-sa must have viewer IAM on each project)."
  type        = string
  default     = ""
}

variable "org_max_hourly_usd" {
  description = "Optional global org-wide hourly FinOps burn cap across all PROVISIONING/PROVISIONED resources (0 = disabled)."
  type        = number
  default     = 0
}

variable "require_peer_approval_above_usd" {
  description = "Optional hourly USD threshold above which 4-eyes peer approval by another APPROVER/ADMIN is required (0 = disabled)."
  type        = number
  default     = 0
}

variable "shared_vpc_subnet" {
  description = "Optional Shared VPC subnetwork self-link for enterprise VM provisioning."
  type        = string
  default     = ""
}

variable "disable_external_ip" {
  description = "If true, provisioned GPU/CPU VMs omit public external IP accessConfigs (VPC-private)."
  type        = bool
  default     = false
}

variable "finops_required_labels" {
  description = "Optional comma-separated key=value FinOps labels automatically attached to provisioned resources (e.g., cost-center=ml-eng,env=prod)."
  type        = string
  default     = ""
}
