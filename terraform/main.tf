locals {
  required_apis = toset([
    "compute.googleapis.com",
    "logging.googleapis.com",
    "firestore.googleapis.com",
    "aiplatform.googleapis.com",
    "run.googleapis.com",
    "iam.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
  ])

  sa_roles = toset(concat([
    "roles/compute.viewer",
    "roles/logging.viewer",
    "roles/datastore.user",
    "roles/aiplatform.user",
  ], var.enable_live_provisioning ? ["roles/compute.instanceAdmin.v1"] : []))
}

# 1. Enable required GCP APIs inside the customer's project
resource "google_project_service" "apis" {
  for_each           = local.required_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# 1b. Customer-owned Artifact Registry repository for the container image
resource "google_artifact_registry_repository" "gpu_hunter_repo" {
  project       = var.project_id
  location      = var.region
  repository_id = "gpu-hunter"
  description   = "Container images for GPU Hunter for Claude (Approach B)"
  format        = "DOCKER"

  depends_on = [google_project_service.apis]
}

# 2. Create Firestore Native database
resource "google_firestore_database" "default" {
  project     = var.project_id
  name        = var.firestore_database_id
  location_id = var.firestore_location
  type        = "FIRESTORE_NATIVE"

  depends_on = [google_project_service.apis]
}

# 3. Create dedicated least-privilege Service Account
resource "google_service_account" "gpu_hunter_sa" {
  project      = var.project_id
  account_id   = "gpu-hunter-sa"
  display_name = "GPU Hunter MCP Service Account (Read-Only Compute + Firestore + Vertex AI)"

  depends_on = [google_project_service.apis]
}

# 4. Bind least-privilege IAM roles to gpu-hunter-sa
resource "google_project_iam_member" "sa_roles" {
  for_each = local.sa_roles
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.gpu_hunter_sa.email}"
}

# 5. Deploy private Cloud Run service (Web UI + /mcp Streamable HTTP endpoint)
resource "google_cloud_run_v2_service" "gpu_hunter" {
  project  = var.project_id
  name     = "gpu-hunter-web-mcp"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.gpu_hunter_sa.email

    containers {
      image = var.image_uri

      ports {
        container_port = 8080
      }

      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "FIRESTORE_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "FIRESTORE_DATABASE"
        value = var.firestore_database_id
      }
      env {
        name  = "VERTEX_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "VERTEX_REGION"
        value = var.vertex_region
      }
      env {
        name  = "VERTEX_CLAUDE_MODEL"
        value = var.claude_model
      }
      env {
        name  = "MCP_AUTH_MODE"
        value = var.enable_claude_ai_connector ? "oauth" : "iam"
      }
      env {
        name  = "MCP_OAUTH_PASSCODE"
        value = var.oauth_passcode
      }
      env {
        name = "MCP_ALLOWED_EMAILS"
        value = join(",", [
          for m in var.authorized_members : trimprefix(m, "user:")
          if startswith(m, "user:")
        ])
      }
      env {
        name  = "DEFAULT_USER_EMAIL"
        value = var.default_user_email
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        startup_cpu_boost = true
      }

      startup_probe {
        http_get {
          path = "/healthz"
          port = 8080
        }
        initial_delay_seconds = 5
        period_seconds        = 5
        timeout_seconds       = 3
        failure_threshold     = 24
      }
    }
  }

  depends_on = [
    google_project_service.apis,
    google_firestore_database.default,
    google_project_iam_member.sa_roles,
  ]
}

# 6. Restrict Cloud Run access to authorized GCP users only (IAM mode)
resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = toset(var.authorized_members)
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.gpu_hunter.name
  role     = "roles/run.invoker"
  member   = each.value
}

# 6b. Optional public Cloud Run ingress when OAuth 2.1 claude.ai Custom Connector is enabled
resource "google_cloud_run_v2_service_iam_member" "public_connector_invoker" {
  count    = var.enable_claude_ai_connector ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.gpu_hunter.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}
