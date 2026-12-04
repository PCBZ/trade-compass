terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.0"
    }
  }
}

provider "google" {
  project = var.gcp_project_id
  region  = var.region
  zone    = var.zone
}

# ── Secret Manager: look up api_key secret ────────────────────
data "google_secret_manager_secret" "api_key" {
  secret_id = "trade-compass-api-key"
}

# ── Service account ───────────────────────────────────────────
resource "google_service_account" "trade_compass" {
  account_id   = "trade-compass-vm"
  display_name = "trade-compass Compute Engine SA"
}

# ── Grant VM SA access to api_key secret ──────────────────────
resource "google_secret_manager_secret_iam_member" "vm_api_key_access" {
  secret_id = data.google_secret_manager_secret.api_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.trade_compass.email}"
}

# ── Resolved bucket name (used consistently across resources) ─
locals {
  bucket_name = coalesce(var.tfstate_bucket, "trade-compass-tfstate-${var.gcp_project_id}")
  # Files that live at sync/ root
  sync_root_files = ["setup_cron.sh", "requirements.txt"]
}

# main.py lives under sync/src/ after src-layout restructure
resource "google_storage_bucket_object" "sync_main" {
  name   = "sync/main.py"
  bucket = local.bucket_name
  source = "${path.module}/../../sync/src/main.py"

  lifecycle {
    ignore_changes = all
  }
}

# The paper-trading modules beside main.py (seed.py, paper.py, ...).
# bootstrap.sh is left alone because a change to the startup script would make
# Terraform replace the VM.
#
# These sync/ objects only seed the bucket for a new VM: Terraform creates them
# and never updates them (ignore_changes). A release owns them after that: it
# publishes the files with a manifest (sync/publish.sh) and the VM installs from
# it (sync/pull_release.sh). If an apply rewrote them from an older checkout,
# they would no longer match the manifest and the release would not install.
resource "google_storage_bucket_object" "sync_src" {
  for_each = setsubtract(fileset("${path.module}/../../sync/src", "*.py"), ["main.py"])
  name     = "sync/${each.value}"
  bucket   = local.bucket_name
  source   = "${path.module}/../../sync/src/${each.value}"

  lifecycle {
    ignore_changes = all
  }
}

resource "google_storage_bucket_object" "sync" {
  for_each = toset(local.sync_root_files)
  name     = "sync/${each.value}"
  bucket   = local.bucket_name
  source   = "${path.module}/../../sync/${each.value}"

  lifecycle {
    ignore_changes = all
  }
}

# ── Grant VM SA read access to sync/ prefix only ─────────────
resource "google_storage_bucket_iam_member" "vm_sync_read" {
  bucket = local.bucket_name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.trade_compass.email}"

  condition {
    title       = "sync_prefix_only"
    description = "Restrict VM SA to sync/ objects only"
    expression  = "resource.name.startsWith(\"projects/_/buckets/${local.bucket_name}/objects/sync/\")"
  }
}

# ── Firewall: allow SSH ───────────────────────────────────────
resource "google_compute_firewall" "allow_ssh" {
  name    = "trade-compass-allow-ssh"
  network = "default"

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }

  source_ranges = var.ssh_allowed_ips
  target_tags   = ["trade-compass"]
}

# ── Static external IP ────────────────────────────────────────
resource "google_compute_address" "trade_compass" {
  name   = "trade-compass-ip"
  region = var.region
}

# ── Compute Engine instance (e2-micro, free tier) ─────────────
resource "google_compute_instance" "trade_compass" {
  name         = "trade-compass"
  machine_type = "e2-micro"
  tags         = ["trade-compass"]

  boot_disk {
    initialize_params {
      image = "ubuntu-os-cloud/ubuntu-2404-lts-amd64"
      size  = 30
      type  = "pd-standard"
    }
  }

  network_interface {
    network = "default"
    access_config {
      nat_ip = google_compute_address.trade_compass.address
    }
  }

  service_account {
    email  = google_service_account.trade_compass.email
    scopes = ["cloud-platform"]
  }

  metadata = {
    enable-oslogin            = "TRUE"
    trade-compass-api-url     = var.api_url
    trade-compass-sync-bucket = local.bucket_name
  }

  depends_on = [
    google_secret_manager_secret_iam_member.vm_api_key_access,
    google_storage_bucket_iam_member.vm_sync_read,
    google_storage_bucket_object.sync,
  ]

  metadata_startup_script = file("${path.module}/bootstrap.sh")

  scheduling {
    automatic_restart   = true
    on_host_maintenance = "MIGRATE"
  }
}
