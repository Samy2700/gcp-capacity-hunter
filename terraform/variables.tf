variable "project_id" {
  description = "Customer GCP Project ID where GPU Hunter will be deployed."
  type        = string
}

variable "region" {
  description = "GCP region for Cloud Run and Artifact Registry."
  type        = string
  default     = "europe-west1"
}

variable "firestore_location" {
  description = "Firestore Native database location (e.g., eur3, nam5, us-central1)."
  type        = string
  default     = "eur3"
}

variable "firestore_database_id" {
  description = "Firestore database ID."
  type        = string
  default     = "gpu-hunter"
}

variable "vertex_region" {
  description = "Vertex AI endpoint region for Claude models (e.g., global, us-east5, europe-west1)."
  type        = string
  default     = "global"
}

variable "claude_model" {
  description = "Vertex AI Model Garden Claude model ID."
  type        = string
  default     = "claude-sonnet-4-6"
}

variable "image_uri" {
  description = "Container image URI for gpu-hunter-web-mcp."
  type        = string
}

variable "authorized_members" {
  description = "List of IAM members allowed to invoke the private Cloud Run service (e.g., ['user:alice@company.com'])."
  type        = list(string)
  default     = []
}

variable "enable_live_provisioning" {
  description = "If true, grants roles/compute.instanceAdmin.v1 to gpu-hunter-sa so approved proposals can create/delete live VMs and Reservations."
  type        = bool
  default     = false
}

variable "enable_claude_ai_connector" {
  description = "If true, exposes Cloud Run publicly with built-in OAuth 2.1 + PKCE auth so claude.ai Web, Chromebook, Desktop, and Mobile custom connectors work directly."
  type        = bool
  default     = false
}

variable "oauth_passcode" {
  description = "Shared access passcode required on the /oauth/authorize and /login pages when enable_claude_ai_connector is true."
  type        = string
  default     = ""
  sensitive   = true
}

variable "default_user_email" {
  description = "Optional default/prefill user email for local proxy fallback or OAuth login form."
  type        = string
  default     = ""
}
