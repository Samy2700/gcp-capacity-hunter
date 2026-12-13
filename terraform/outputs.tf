output "cloud_run_url" {
  description = "Cloud Run backend URL (IAM-protected in 'iam' and 'api_gateway' modes)."
  value       = google_cloud_run_v2_service.gpu_hunter.uri
}

output "api_gateway_url" {
  description = "Governed GCP API Gateway HTTPS URL (non-empty when access_mode = 'api_gateway')."
  value       = local.use_api_gateway ? "https://${google_api_gateway_gateway.gpu_hunter[0].default_hostname}" : ""
}

output "connector_url" {
  description = "Remote MCP Connector HTTPS URL for Claude (claude.ai / Desktop / Mobile) and Gemini CLI."
  value = (
    local.use_api_gateway
    ? "https://${google_api_gateway_gateway.gpu_hunter[0].default_hostname}/mcp"
    : "${google_cloud_run_v2_service.gpu_hunter.uri}/mcp"
  )
}

output "oidc_redirect_uri" {
  description = "Authorized Redirect URI to register in Google Cloud / Corporate OIDC OAuth Client."
  value = (
    local.use_api_gateway
    ? "https://${google_api_gateway_gateway.gpu_hunter[0].default_hostname}/oauth/idp/callback"
    : "${google_cloud_run_v2_service.gpu_hunter.uri}/oauth/idp/callback"
  )
}

output "mcp_endpoint_url" {
  description = "Direct Cloud Run Streamable HTTP MCP endpoint URL (used by local IAM proxy / connect_claude.sh)."
  value       = "${google_cloud_run_v2_service.gpu_hunter.uri}/mcp/"
}

output "artifact_registry_url" {
  description = "Customer Artifact Registry Docker repository URL."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.gpu_hunter_repo.repository_id}"
}

output "service_account_email" {
  description = "Least-privilege Service Account running the MCP server."
  value       = google_service_account.gpu_hunter_sa.email
}

output "proxy_command" {
  description = "Command to tunnel both the Web UI and /mcp endpoint locally over IAM auth."
  value       = "gcloud run services proxy ${google_cloud_run_v2_service.gpu_hunter.name} --project=${var.project_id} --region=${var.region} --port=8081"
}

output "claude_code_mcp_add_command" {
  description = "Command to attach the proxied MCP server directly to Claude Code CLI."
  value       = "claude mcp add --transport http capacity-hunter http://127.0.0.1:8081/mcp"
}

output "gemini_cli_mcp_add_command" {
  description = "Command to attach Capacity Hunter directly to Gemini CLI."
  value = (
    local.use_oauth
    ? "gemini mcp add --transport http capacity-hunter ${local.use_api_gateway ? "https://${google_api_gateway_gateway.gpu_hunter[0].default_hostname}/mcp" : "${google_cloud_run_v2_service.gpu_hunter.uri}/mcp"}"
    : "gemini mcp add --transport http capacity-hunter http://127.0.0.1:8081/mcp"
  )
}

output "access_mode" {
  description = "Active access & compliance profile ('iam', 'api_gateway', or 'direct_oauth')."
  value       = local.effective_access_mode
}

output "auth_mode" {
  description = "Active application auth mode ('oauth' for Remote Connector + SSO/OAuth 2.1, 'iam' for Private IAM)."
  value       = local.use_oauth ? "oauth" : "iam"
}

output "secret_manager_enabled" {
  description = "Whether OAuth secrets are stored in Google Cloud Secret Manager."
  value       = local.use_secret_manager
}

output "vertex_chat_enabled" {
  description = "Whether opt-in in-app Vertex AI Chat (aiplatform.googleapis.com) is enabled."
  value       = var.enable_vertex_chat
}

output "allow_chat_approval" {
  description = "Whether live spend approvals are permitted in AI chat (true) or restricted strictly to the Web Dashboard (false)."
  value       = var.allow_chat_approval
}
