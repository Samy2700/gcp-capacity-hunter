output "cloud_run_url" {
  description = "Private Cloud Run Web UI URL."
  value       = google_cloud_run_v2_service.gpu_hunter.uri
}

output "mcp_endpoint_url" {
  description = "Streamable HTTP MCP endpoint URL (accessible via Cloud Run proxy / IAM)."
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
  value       = "claude mcp add --transport http gcp-gpu-hunter http://127.0.0.1:8081/mcp"
}

output "auth_mode" {
  description = "Active authentication mode ('oauth' for claude.ai Remote Connector + local Desktop, 'iam' for Private IAM)."
  value       = var.enable_claude_ai_connector ? "oauth" : "iam"
}
