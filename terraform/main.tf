locals {
  effective_access_mode = (
    var.access_mode != "iam"
    ? var.access_mode
    : (var.enable_claude_ai_connector ? "direct_oauth" : "iam")
  )
  use_oauth             = local.effective_access_mode != "iam"
  use_api_gateway       = local.effective_access_mode == "api_gateway"
  use_secret_manager    = local.use_oauth && var.use_secret_manager
  oidc_auth_enabled     = local.use_oauth && var.oidc_client_id != ""
  passcode_auth_enabled = local.use_oauth && (var.enable_passcode_auth != null ? var.enable_passcode_auth : var.oidc_client_id == "")

  api_gateway_supported_regions = toset([
    "asia-east1",
    "asia-northeast1",
    "asia-southeast1",
    "australia-southeast1",
    "europe-west1",
    "europe-west2",
    "us-central1",
    "us-east1",
    "us-east4",
    "us-west2",
  ])

  resolved_api_gateway_region = (
    var.api_gateway_region != ""
    ? var.api_gateway_region
    : (
      contains(local.api_gateway_supported_regions, var.region)
      ? var.region
      : (
        startswith(var.region, "europe-") ? "europe-west1" : (
          startswith(var.region, "asia-") ? "asia-southeast1" : "us-central1"
        )
      )
    )
  )

  required_apis = toset(concat(
    [
      "compute.googleapis.com",
      "logging.googleapis.com",
      "firestore.googleapis.com",
      "run.googleapis.com",
      "iam.googleapis.com",
      "artifactregistry.googleapis.com",
      "cloudbuild.googleapis.com",
    ],
    var.enable_vertex_chat ? ["aiplatform.googleapis.com"] : [],
    local.use_secret_manager ? ["secretmanager.googleapis.com"] : [],
    local.use_api_gateway ? [
      "apigateway.googleapis.com",
      "servicemanagement.googleapis.com",
      "servicecontrol.googleapis.com",
    ] : []
  ))

  sa_roles = toset(concat(
    [
      "roles/compute.viewer",
      "roles/logging.viewer",
      "roles/datastore.user",
    ],
    var.enable_vertex_chat ? ["roles/aiplatform.user"] : [],
    var.enable_live_provisioning ? [
      "roles/compute.instanceAdmin.v1",
      "roles/compute.futureReservationUser",
    ] : []
  ))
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
  description   = "Container images for Capacity Hunter"
  format        = "DOCKER"

  depends_on = [google_project_service.apis]
}

# 2. Create isolated Firestore Native database
resource "google_firestore_database" "default" {
  project                 = var.project_id
  name                    = var.firestore_database_id
  location_id             = var.firestore_location
  type                    = "FIRESTORE_NATIVE"
  delete_protection_state = "DELETE_PROTECTION_DISABLED"
  deletion_policy         = "DELETE"

  depends_on = [google_project_service.apis]
}

# 3. Create dedicated least-privilege Service Account for Cloud Run runtime
resource "google_service_account" "gpu_hunter_sa" {
  project      = var.project_id
  account_id   = "gpu-hunter-sa"
  display_name = "Capacity Hunter MCP Service Account (Least-Privilege Compute + Firestore)"

  depends_on = [google_project_service.apis]
}

# 3b. Dedicated least-privilege Service Account for GCP API Gateway -> Cloud Run IAM auth
resource "google_service_account" "apigw_sa" {
  count        = local.use_api_gateway ? 1 : 0
  project      = var.project_id
  account_id   = "gpu-hunter-apigw-sa"
  display_name = "Capacity Hunter API Gateway Invoker Service Account"

  depends_on = [google_project_service.apis]
}

# 4. Bind least-privilege IAM roles to gpu-hunter-sa
resource "google_project_iam_member" "sa_roles" {
  for_each = local.sa_roles
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.gpu_hunter_sa.email}"
}

# 4b. Google Cloud Secret Manager secrets for OAuth credentials (per-secret least-privilege IAM)
resource "google_secret_manager_secret" "oauth_session_secret" {
  count     = local.use_secret_manager ? 1 : 0
  project   = var.project_id
  secret_id = "capacity-hunter-session-secret"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "oauth_session_secret" {
  count       = local.use_secret_manager ? 1 : 0
  secret      = google_secret_manager_secret.oauth_session_secret[0].id
  secret_data = coalesce(var.oauth_session_secret, "__AUTO__")
}

resource "google_secret_manager_secret_iam_member" "oauth_session_secret_accessor" {
  count     = local.use_secret_manager ? 1 : 0
  project   = var.project_id
  secret_id = google_secret_manager_secret.oauth_session_secret[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.gpu_hunter_sa.email}"
}

resource "google_secret_manager_secret" "oauth_passcode" {
  count     = local.use_secret_manager && local.passcode_auth_enabled ? 1 : 0
  project   = var.project_id
  secret_id = "capacity-hunter-oauth-passcode"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "oauth_passcode" {
  count       = local.use_secret_manager && local.passcode_auth_enabled ? 1 : 0
  secret      = google_secret_manager_secret.oauth_passcode[0].id
  secret_data = var.oauth_passcode
}

resource "google_secret_manager_secret_iam_member" "oauth_passcode_accessor" {
  count     = local.use_secret_manager && local.passcode_auth_enabled ? 1 : 0
  project   = var.project_id
  secret_id = google_secret_manager_secret.oauth_passcode[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.gpu_hunter_sa.email}"
}

resource "google_secret_manager_secret" "oidc_client_secret" {
  count     = local.use_secret_manager && local.oidc_auth_enabled ? 1 : 0
  project   = var.project_id
  secret_id = "capacity-hunter-oidc-client-secret"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "oidc_client_secret" {
  count       = local.use_secret_manager && local.oidc_auth_enabled ? 1 : 0
  secret      = google_secret_manager_secret.oidc_client_secret[0].id
  secret_data = var.oidc_client_secret
}

resource "google_secret_manager_secret_iam_member" "oidc_client_secret_accessor" {
  count     = local.use_secret_manager && local.oidc_auth_enabled ? 1 : 0
  project   = var.project_id
  secret_id = google_secret_manager_secret.oidc_client_secret[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.gpu_hunter_sa.email}"
}

# 5. Deploy Cloud Run service (Web UI + /mcp Streamable HTTP endpoint)
# Note: In both 'iam' and 'api_gateway' modes, invoker_iam_disabled stays FALSE so Cloud Run
# remains 100% IAM-protected and compliant with constraints/run.managed.requireInvokerIam.
resource "google_cloud_run_v2_service" "gpu_hunter" {
  project              = var.project_id
  name                 = "gpu-hunter-web-mcp"
  location             = var.region
  ingress              = var.cloud_run_ingress
  invoker_iam_disabled = local.effective_access_mode == "direct_oauth"
  deletion_protection  = false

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
        name  = "ENABLE_VERTEX_CHAT"
        value = var.enable_vertex_chat ? "true" : "false"
      }
      env {
        name  = "ENABLE_LIVE_PROVISIONING"
        value = var.enable_live_provisioning ? "true" : "false"
      }
      env {
        name  = "ALLOW_CHAT_APPROVAL"
        value = var.allow_chat_approval ? "true" : "false"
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
        value = local.use_oauth ? "oauth" : "iam"
      }

      dynamic "env" {
        for_each = local.use_secret_manager && local.passcode_auth_enabled ? [1] : []
        content {
          name = "MCP_OAUTH_PASSCODE"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.oauth_passcode[0].secret_id
              version = basename(google_secret_manager_secret_version.oauth_passcode[0].name)
            }
          }
        }
      }
      dynamic "env" {
        for_each = !local.use_secret_manager && local.passcode_auth_enabled ? [1] : []
        content {
          name  = "MCP_OAUTH_PASSCODE"
          value = var.oauth_passcode
        }
      }

      dynamic "env" {
        for_each = local.use_secret_manager ? [1] : []
        content {
          name = "MCP_SESSION_SECRET"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.oauth_session_secret[0].secret_id
              version = basename(google_secret_manager_secret_version.oauth_session_secret[0].name)
            }
          }
        }
      }
      dynamic "env" {
        for_each = !local.use_secret_manager && local.use_oauth ? [1] : []
        content {
          name  = "MCP_SESSION_SECRET"
          value = var.oauth_session_secret
        }
      }

      dynamic "env" {
        for_each = local.use_secret_manager && local.oidc_auth_enabled ? [1] : []
        content {
          name = "OIDC_CLIENT_SECRET"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.oidc_client_secret[0].secret_id
              version = basename(google_secret_manager_secret_version.oidc_client_secret[0].name)
            }
          }
        }
      }
      dynamic "env" {
        for_each = !local.use_secret_manager && local.oidc_auth_enabled ? [1] : []
        content {
          name  = "OIDC_CLIENT_SECRET"
          value = var.oidc_client_secret
        }
      }

      env {
        name  = "OIDC_ISSUER_URL"
        value = var.oidc_issuer_url
      }
      env {
        name  = "OIDC_CLIENT_ID"
        value = var.oidc_client_id
      }
      env {
        name  = "OIDC_ALLOWED_DOMAINS"
        value = join(",", var.oidc_allowed_domains)
      }
      env {
        name  = "TRUSTED_GATEWAY_SA_EMAIL"
        value = local.use_api_gateway ? google_service_account.apigw_sa[0].email : ""
      }
      env {
        name  = "PUBLIC_BASE_URL"
        value = var.public_base_url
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
    google_secret_manager_secret_version.oauth_session_secret,
    google_secret_manager_secret_iam_member.oauth_session_secret_accessor,
    google_secret_manager_secret_version.oauth_passcode,
    google_secret_manager_secret_iam_member.oauth_passcode_accessor,
    google_secret_manager_secret_version.oidc_client_secret,
    google_secret_manager_secret_iam_member.oidc_client_secret_accessor,
  ]
}

# 6. Restrict Cloud Run access to authorized GCP users only
resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = toset(var.authorized_members)
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.gpu_hunter.name
  role     = "roles/run.invoker"
  member   = each.value
}

# 6b. Grant ONLY the dedicated API Gateway Service Account roles/run.invoker
resource "google_cloud_run_v2_service_iam_member" "apigw_invoker" {
  count    = local.use_api_gateway ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.gpu_hunter.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.apigw_sa[0].email}"
}

# 7. Governed GCP API Gateway (Enterprise Zero-Trust public HTTPS front door to IAM-private Cloud Run)
resource "google_api_gateway_api" "gpu_hunter" {
  count        = local.use_api_gateway ? 1 : 0
  provider     = google-beta
  project      = var.project_id
  api_id       = "capacity-hunter-api"
  display_name = "Capacity Hunter MCP API"

  depends_on = [google_project_service.apis]
}

resource "google_api_gateway_api_config" "gpu_hunter" {
  count                = local.use_api_gateway ? 1 : 0
  provider             = google-beta
  project              = var.project_id
  api                  = google_api_gateway_api.gpu_hunter[0].api_id
  api_config_id_prefix = "capacity-hunter-cfg-"
  display_name         = "Capacity Hunter MCP Config"

  openapi_documents {
    document {
      path = "spec.yaml"
      contents = base64encode(templatefile("${path.module}/api_gateway.yaml.tftpl", {
        cloud_run_url = google_cloud_run_v2_service.gpu_hunter.uri
      }))
    }
  }

  gateway_config {
    backend_config {
      google_service_account = google_service_account.apigw_sa[0].email
    }
  }

  lifecycle {
    create_before_destroy = true
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.apigw_invoker,
  ]
}

# 7b. Enable the API Gateway's auto-generated Managed Service in the customer's project
resource "google_project_service" "apigw_managed_service" {
  count              = local.use_api_gateway ? 1 : 0
  project            = var.project_id
  service            = google_api_gateway_api.gpu_hunter[0].managed_service
  disable_on_destroy = false

  depends_on = [
    google_api_gateway_api.gpu_hunter,
  ]
}

resource "google_api_gateway_gateway" "gpu_hunter" {
  count        = local.use_api_gateway ? 1 : 0
  provider     = google-beta
  project      = var.project_id
  region       = local.resolved_api_gateway_region
  api_config   = google_api_gateway_api_config.gpu_hunter[0].id
  gateway_id   = "capacity-hunter-gw"
  display_name = "Capacity Hunter MCP Gateway"

  depends_on = [
    google_project_service.apigw_managed_service,
  ]
}
