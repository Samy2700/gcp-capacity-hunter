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
  default     = "(default)"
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
