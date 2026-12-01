terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.0"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.0"
    }
    time = {
      source  = "hashicorp/time"
      version = "~> 0.11"
    }
  }
}

provider "google" {
  project = var.gcp_project_id
  region  = var.region
}

data "google_project" "project" {
  project_id = var.gcp_project_id
}

# ── Remote state: read API URL + key from cloud_run ───────────────────────────
data "terraform_remote_state" "cloud_run" {
  backend = "gcs"
  config = {
    bucket = coalesce(var.tfstate_bucket, "trade-compass-tfstate-${var.gcp_project_id}")
    prefix = "cloud_run"
  }
}

# ── Image: reuse existing Artifact Registry repo ──────────────────────────────
locals {
  src_hash      = sha1(join("", [for f in sort(fileset("${path.root}/../../bot/src", "**")) : filesha1("${path.root}/../../bot/src/${f}")]))
  image         = "${var.region}-docker.pkg.dev/${var.gcp_project_id}/trade-compass/bot:${local.src_hash}"
  cloudbuild_sa = "serviceAccount:${data.google_project.project.number}-compute@developer.gserviceaccount.com"
}

# ── Build and push bot image via Cloud Build ──────────────────────────────────
resource "null_resource" "build_push" {
  triggers = {
    src_hash = local.src_hash
  }

  provisioner "local-exec" {
    command = "gcloud builds submit ${path.root}/../../bot --tag ${local.image} --project ${var.gcp_project_id} --suppress-logs"
  }
}

# ── Service account ───────────────────────────────────────────────────────────
resource "google_service_account" "bot" {
  account_id   = "trade-compass-bot"
  display_name = "trade-compass Bot Cloud Run SA"
}

# Cloud Scheduler signs its calls to /push and /report as this account, and the
# bot accepts those routes from no one else (#101). It needs no roles: the
# service is public, so the bot checks the token itself. The deployer's
# project-wide iam.serviceAccountUser lets it attach the account to the jobs.
resource "google_service_account" "scheduler" {
  account_id   = "trade-compass-scheduler"
  display_name = "trade-compass Cloud Scheduler caller"
}

locals {
  # What the tokens are issued for. A fixed name rather than the service URL,
  # which the service's own settings cannot refer to.
  scheduler_audience = "trade-compass-bot-scheduled"
}

resource "google_artifact_registry_repository_iam_member" "bot_image_pull" {
  location   = var.region
  repository = "trade-compass"
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.bot.email}"
}

# ── Secrets ───────────────────────────────────────────────────────────────────
resource "google_secret_manager_secret" "telegram_bot_token" {
  secret_id = "trade-compass-telegram-bot-token"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "telegram_bot_token" {
  secret      = google_secret_manager_secret.telegram_bot_token.id
  secret_data = var.telegram_bot_token
}

resource "google_secret_manager_secret" "telegram_chat_id" {
  secret_id = "trade-compass-telegram-chat-id"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "telegram_chat_id" {
  secret      = google_secret_manager_secret.telegram_chat_id.id
  secret_data = var.telegram_chat_id
}

resource "google_secret_manager_secret" "fmp_api_key" {
  secret_id = "trade-compass-fmp-api-key"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "fmp_api_key" {
  secret      = google_secret_manager_secret.fmp_api_key.id
  secret_data = var.fmp_api_key
}

resource "google_secret_manager_secret" "gemini_api_key" {
  secret_id = "trade-compass-gemini-api-key"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "gemini_api_key" {
  secret      = google_secret_manager_secret.gemini_api_key.id
  secret_data = var.gemini_api_key
}

# Signs the links to the daily report page. The bot is public (the Telegram
# webhook needs it), so the page needs an unguessable link; replacing this key
# (terraform apply -replace=random_password.report_link_key) revokes them all,
# because the service reads this exact version (see REPORT_LINK_KEY below).
resource "random_password" "report_link_key" {
  length  = 48
  special = false
}

resource "google_secret_manager_secret" "report_link_key" {
  secret_id = "trade-compass-report-link-key"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "report_link_key" {
  secret      = google_secret_manager_secret.report_link_key.id
  secret_data = random_password.report_link_key.result
}

# ── Grant bot SA access to all secrets ───────────────────────────────────────
locals {
  bot_secrets = [
    google_secret_manager_secret.telegram_bot_token.id,
    google_secret_manager_secret.telegram_chat_id.id,
    google_secret_manager_secret.fmp_api_key.id,
    google_secret_manager_secret.gemini_api_key.id,
    google_secret_manager_secret.report_link_key.id,
  ]
}

resource "google_secret_manager_secret_iam_member" "bot_secret_access" {
  count     = length(local.bot_secrets)
  secret_id = local.bot_secrets[count.index]
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.bot.email}"
}

# Also grant access to API key secret (owned by cloud_run module)
resource "google_secret_manager_secret_iam_member" "bot_api_key_access" {
  secret_id = "trade-compass-api-key"
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.bot.email}"
}

# ── Cloud Run service ─────────────────────────────────────────────────────────
resource "google_cloud_run_v2_service" "bot" {
  name     = "trade-compass-bot"
  location = var.region

  template {
    service_account = google_service_account.bot.email

    # A scheduled push runs the whole portfolio sweep inside its request. With
    # the slower Gemini models a holding can take minutes, and the default 300 s
    # cut every push on 2026-11-09 off before its message was sent. Matches the
    # Scheduler's attempt_deadline below.
    timeout = "1800s"

    containers {
      image = local.image

      env {
        name = "TELEGRAM_BOT_TOKEN"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.telegram_bot_token.secret_id
            version = "latest"
          }
        }
      }

      env {
        name = "TELEGRAM_CHAT_ID"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.telegram_chat_id.secret_id
            version = "latest"
          }
        }
      }

      env {
        name = "FMP_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.fmp_api_key.secret_id
            version = "latest"
          }
        }
      }

      env {
        name = "GEMINI_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gemini_api_key.secret_id
            version = "latest"
          }
        }
      }

      env {
        name = "REPORT_LINK_KEY"
        value_source {
          secret_key_ref {
            secret = google_secret_manager_secret.report_link_key.secret_id
            # Pinned, not "latest": a new key then changes the service and rolls
            # out a revision, so running instances stop accepting the old links.
            version = google_secret_manager_secret_version.report_link_key.version
          }
        }
      }

      env {
        name  = "API_URL"
        value = data.terraform_remote_state.cloud_run.outputs.service_url
      }

      env {
        name  = "SCHEDULER_AUDIENCE"
        value = local.scheduler_audience
      }

      env {
        name  = "SCHEDULER_CALLER_ID"
        value = google_service_account.scheduler.unique_id
      }

      env {
        name  = "SEC_CONTACT"
        value = var.sec_contact
      }

      env {
        name = "API_KEY"
        value_source {
          secret_key_ref {
            secret  = "trade-compass-api-key"
            version = "latest"
          }
        }
      }

      resources {
        limits = {
          memory = "1Gi"
          cpu    = "1"
        }

        # Bill CPU only while a request is in flight. The provider defaults this
        # to false — CPU always allocated — which bills the container's whole
        # lifetime, including the idle stretches between scheduled pushes.
        cpu_idle = true
      }
    }
  }

  depends_on = [
    null_resource.build_push,
    google_secret_manager_secret_iam_member.bot_secret_access,
    google_secret_manager_secret_iam_member.bot_api_key_access,
    google_secret_manager_secret_version.gemini_api_key,
    google_secret_manager_secret_version.report_link_key,
  ]
}

# ── Allow unauthenticated (Telegram webhook needs public access) ──────────────
# So Cloud Run checks no caller. /push and /report check Scheduler's token in
# the bot instead (see the scheduler account above).
resource "google_cloud_run_v2_service_iam_member" "public" {
  name     = google_cloud_run_v2_service.bot.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ── Cloud Scheduler: 5 daily push notifications ───────────────────────────────
# Times are US Eastern, so they follow the market through daylight saving.
# pre_market  09:25  before the open
# morning     11:00
# noon        12:30
# afternoon   14:30
# post_market 16:05  after the close

locals {
  push_schedules = {
    pre_market  = "25 9 * * 1-5"
    morning     = "0 11 * * 1-5"
    noon        = "30 12 * * 1-5"
    afternoon   = "30 14 * * 1-5"
    post_market = "5 16 * * 1-5"
  }
}

# attempt_deadline is Cloud Scheduler's maximum for HTTP targets and equals the
# bot's request timeout, so the Scheduler does not give up (and retry) on a
# sweep that is still running.
resource "google_cloud_scheduler_job" "push" {
  for_each = local.push_schedules

  name             = "trade-compass-push-${each.key}"
  description      = "trade-compass bot ${each.key} push"
  schedule         = each.value
  time_zone        = "America/New_York"
  attempt_deadline = "1800s"

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.bot.uri}/push"
    body        = base64encode(jsonencode({ type = each.key }))
    headers = {
      "Content-Type" = "application/json"
    }

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = local.scheduler_audience
    }
  }

  depends_on = [google_cloud_run_v2_service.bot]
}

# The paper-trading experiment's daily report (#84). The VM values the day at
# about 16:15 ET and stores it; this asks the bot to send it. Reading and
# sending one record is quick, so a short deadline is enough.
resource "google_cloud_scheduler_job" "report" {
  name             = "trade-compass-report"
  description      = "trade-compass paper-trading daily report"
  schedule         = "30 16 * * 1-5"
  time_zone        = "America/New_York"
  attempt_deadline = "60s"

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.bot.uri}/report"

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = local.scheduler_audience
    }
  }

  depends_on = [google_cloud_run_v2_service.bot]
}

# ── Decision log → BigQuery (eval corpus) ─────────────────────────────────────
# _Default keeps 30 days; sinks are not retroactive, so this ships with the
# logging that feeds it.
resource "google_bigquery_dataset" "eval" {
  dataset_id  = "trade_compass_eval"
  location    = var.region
  description = "Decision records (prompt + verdict) captured as the LLM eval corpus."
}

resource "google_logging_project_sink" "decisions" {
  name        = "trade-compass-decisions"
  destination = "bigquery.googleapis.com/projects/${var.gcp_project_id}/datasets/${google_bigquery_dataset.eval.dataset_id}"

  # One event type from one service: single schema, bounded volume.
  filter = <<-FILTER
    resource.type="cloud_run_revision"
    resource.labels.service_name="${google_cloud_run_v2_service.bot.name}"
    jsonPayload.event_type="decision"
  FILTER

  unique_writer_identity = true

  bigquery_options {
    use_partitioned_tables = true
  }
}

# Without this the sink reports healthy and never writes a row.
resource "google_bigquery_dataset_iam_member" "sink_writer" {
  dataset_id = google_bigquery_dataset.eval.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = google_logging_project_sink.decisions.writer_identity
}
