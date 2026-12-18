locals {
  effective_access_mode = (
    var.access_mode != "iam"
    ? var.access_mode
    : (var.enable_claude_ai_connector ? "direct_oauth" : "iam")
  )
  use_oauth             = local.effective_access_mode != "iam"
  use_api_gateway       = local.effective_access_mode == "api_gateway"
  has_smtp_password     = nonsensitive(var.smtp_password != "")
  has_resend_api_key    = nonsensitive(var.resend_api_key != "")
  has_sendgrid_api_key  = nonsensitive(var.sendgrid_api_key != "")
  use_secret_manager    = (local.use_oauth || local.has_smtp_password || local.has_resend_api_key || local.has_sendgrid_api_key) && var.use_secret_manager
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
      "tpu.googleapis.com",
      "cloudquotas.googleapis.com",
      "cloudbilling.googleapis.com",
      "monitoring.googleapis.com",
      "logging.googleapis.com",
      "firestore.googleapis.com",
      "run.googleapis.com",
      "iam.googleapis.com",
      "artifactregistry.googleapis.com",
      "cloudbuild.googleapis.com",
    ],
    var.enable_vertex_ai_escalation ? ["aiplatform.googleapis.com"] : [],
    local.use_secret_manager ? ["secretmanager.googleapis.com"] : [],
    var.enable_background_scheduler ? ["cloudscheduler.googleapis.com"] : [],
    local.use_api_gateway ? [
      "apigateway.googleapis.com",
      "servicemanagement.googleapis.com",
      "servicecontrol.googleapis.com",
    ] : []
  ))

  sa_roles = toset(concat(
    [
      "roles/compute.viewer",
      "roles/tpu.viewer",
      "roles/cloudquotas.viewer",
      "roles/monitoring.viewer",
      "roles/logging.viewer",
      "roles/datastore.user",
    ],
    var.enable_vertex_ai_escalation ? [
      "roles/aiplatform.user",
    ] : [],
    var.enable_live_provisioning ? [
      "roles/compute.instanceAdmin.v1",
      "roles/compute.futureReservationUser",
      "roles/tpu.admin",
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

# 3c. Dedicated least-privilege Service Account for Cloud Scheduler -> Cloud Run /internal/worker/tick
resource "google_service_account" "scheduler_sa" {
  count        = var.enable_background_scheduler ? 1 : 0
  project      = var.project_id
  account_id   = "gpu-hunter-scheduler-sa"
  display_name = "Capacity Hunter Background Scheduler Service Account"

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
  count     = local.use_secret_manager && local.use_oauth ? 1 : 0
  project   = var.project_id
  secret_id = "capacity-hunter-session-secret"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "oauth_session_secret" {
  count       = local.use_secret_manager && local.use_oauth ? 1 : 0
  secret      = google_secret_manager_secret.oauth_session_secret[0].id
  secret_data = coalesce(var.oauth_session_secret, "__AUTO__")
}

resource "google_secret_manager_secret_iam_member" "oauth_session_secret_accessor" {
  count     = local.use_secret_manager && local.use_oauth ? 1 : 0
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

# 4c. Optional Secret Manager secrets for live email notifications (SMTP / Resend / SendGrid)
resource "google_secret_manager_secret" "smtp_password" {
  count     = local.use_secret_manager && local.has_smtp_password ? 1 : 0
  project   = var.project_id
  secret_id = "capacity-hunter-smtp-password"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "smtp_password" {
  count       = local.use_secret_manager && local.has_smtp_password ? 1 : 0
  secret      = google_secret_manager_secret.smtp_password[0].id
  secret_data = var.smtp_password
}

resource "google_secret_manager_secret_iam_member" "smtp_password_accessor" {
  count     = local.use_secret_manager && local.has_smtp_password ? 1 : 0
  project   = var.project_id
  secret_id = google_secret_manager_secret.smtp_password[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.gpu_hunter_sa.email}"
}

resource "google_secret_manager_secret" "resend_api_key" {
  count     = local.use_secret_manager && local.has_resend_api_key ? 1 : 0
  project   = var.project_id
  secret_id = "capacity-hunter-resend-api-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "resend_api_key" {
  count       = local.use_secret_manager && local.has_resend_api_key ? 1 : 0
  secret      = google_secret_manager_secret.resend_api_key[0].id
  secret_data = var.resend_api_key
}

resource "google_secret_manager_secret_iam_member" "resend_api_key_accessor" {
  count     = local.use_secret_manager && local.has_resend_api_key ? 1 : 0
  project   = var.project_id
  secret_id = google_secret_manager_secret.resend_api_key[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.gpu_hunter_sa.email}"
}

resource "google_secret_manager_secret" "sendgrid_api_key" {
  count     = local.use_secret_manager && local.has_sendgrid_api_key ? 1 : 0
  project   = var.project_id
  secret_id = "capacity-hunter-sendgrid-api-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "sendgrid_api_key" {
  count       = local.use_secret_manager && local.has_sendgrid_api_key ? 1 : 0
  secret      = google_secret_manager_secret.sendgrid_api_key[0].id
  secret_data = var.sendgrid_api_key
}

resource "google_secret_manager_secret_iam_member" "sendgrid_api_key_accessor" {
  count     = local.use_secret_manager && local.has_sendgrid_api_key ? 1 : 0
  project   = var.project_id
  secret_id = google_secret_manager_secret.sendgrid_api_key[0].secret_id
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
    timeout         = "300s"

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
        name  = "ENABLE_LIVE_PROVISIONING"
        value = var.enable_live_provisioning ? "true" : "false"
      }
      env {
        name  = "ALLOW_CHAT_APPROVAL"
        value = var.allow_chat_approval ? "true" : "false"
      }
      env {
        name  = "ENABLE_VERTEX_AI_ESCALATION"
        value = var.enable_vertex_ai_escalation ? "true" : "false"
      }
      env {
        name  = "VERTEX_AI_LOCATION"
        value = var.vertex_ai_location != "" ? var.vertex_ai_location : var.region
      }
      env {
        name  = "VERTEX_AI_MODEL"
        value = var.vertex_ai_model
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
        for_each = local.use_secret_manager && local.use_oauth ? [1] : []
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
        name  = "TRUSTED_SCHEDULER_SA_EMAIL"
        value = var.enable_background_scheduler ? google_service_account.scheduler_sa[0].email : ""
      }
      env {
        name  = "SMTP_HOST"
        value = var.smtp_host
      }
      env {
        name  = "SMTP_PORT"
        value = tostring(var.smtp_port)
      }
      env {
        name  = "SMTP_USERNAME"
        value = var.smtp_username
      }
      env {
        name  = "EMAIL_FROM"
        value = var.email_from
      }

      dynamic "env" {
        for_each = local.use_secret_manager && local.has_smtp_password ? [1] : []
        content {
          name = "SMTP_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.smtp_password[0].secret_id
              version = basename(google_secret_manager_secret_version.smtp_password[0].name)
            }
          }
        }
      }
      dynamic "env" {
        for_each = !local.use_secret_manager && local.has_smtp_password ? [1] : []
        content {
          name  = "SMTP_PASSWORD"
          value = var.smtp_password
        }
      }

      dynamic "env" {
        for_each = local.use_secret_manager && local.has_resend_api_key ? [1] : []
        content {
          name = "RESEND_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.resend_api_key[0].secret_id
              version = basename(google_secret_manager_secret_version.resend_api_key[0].name)
            }
          }
        }
      }
      dynamic "env" {
        for_each = !local.use_secret_manager && local.has_resend_api_key ? [1] : []
        content {
          name  = "RESEND_API_KEY"
          value = var.resend_api_key
        }
      }

      dynamic "env" {
        for_each = local.use_secret_manager && local.has_sendgrid_api_key ? [1] : []
        content {
          name = "SENDGRID_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.sendgrid_api_key[0].secret_id
              version = basename(google_secret_manager_secret_version.sendgrid_api_key[0].name)
            }
          }
        }
      }
      dynamic "env" {
        for_each = !local.use_secret_manager && local.has_sendgrid_api_key ? [1] : []
        content {
          name  = "SENDGRID_API_KEY"
          value = var.sendgrid_api_key
        }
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
      env {
        name  = "ALLOWED_TARGET_PROJECTS"
        value = var.allowed_target_projects
      }
      env {
        name  = "ORG_MAX_HOURLY_USD"
        value = tostring(var.org_max_hourly_usd)
      }
      env {
        name  = "REQUIRE_PEER_APPROVAL_ABOVE_USD"
        value = tostring(var.require_peer_approval_above_usd)
      }
      env {
        name  = "SHARED_VPC_SUBNET"
        value = var.shared_vpc_subnet
      }
      env {
        name  = "DISABLE_EXTERNAL_IP"
        value = var.disable_external_ip ? "true" : "false"
      }
      env {
        name  = "FINOPS_REQUIRED_LABELS"
        value = var.finops_required_labels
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
    google_secret_manager_secret_version.smtp_password,
    google_secret_manager_secret_iam_member.smtp_password_accessor,
    google_secret_manager_secret_version.resend_api_key,
    google_secret_manager_secret_iam_member.resend_api_key_accessor,
    google_secret_manager_secret_version.sendgrid_api_key,
    google_secret_manager_secret_iam_member.sendgrid_api_key_accessor,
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

# 6c. Grant ONLY the dedicated Cloud Scheduler Service Account roles/run.invoker
resource "google_cloud_run_v2_service_iam_member" "scheduler_invoker" {
  count    = var.enable_background_scheduler ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.gpu_hunter.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler_sa[0].email}"
}

# 6d. GCP Cloud Scheduler job driving the autonomous 7-day background hunting loop every 5 minutes
resource "google_cloud_scheduler_job" "background_hunter_tick" {
  count            = var.enable_background_scheduler ? 1 : 0
  project          = var.project_id
  region           = var.region
  name             = "capacity-hunter-tick"
  description      = "Triggers Capacity Hunter v2 autonomous background GPU hunt & provisioning sync tick."
  schedule         = var.background_tick_schedule
  time_zone        = "Etc/UTC"
  attempt_deadline = "320s"

  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.gpu_hunter.uri}/internal/worker/tick"

    oidc_token {
      service_account_email = google_service_account.scheduler_sa[0].email
      audience              = google_cloud_run_v2_service.gpu_hunter.uri
    }
  }

  depends_on = [
    google_project_service.apis,
    google_cloud_run_v2_service_iam_member.scheduler_invoker,
  ]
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
    google_api_gateway_api_config.gpu_hunter,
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
