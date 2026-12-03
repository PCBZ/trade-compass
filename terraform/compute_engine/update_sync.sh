#!/bin/bash
# Deliver the sync code in this checkout to the VM (#104's steps, until #105
# makes releases do it).
#
#   bash terraform/compute_engine/update_sync.sh           # upload, pull, cron
#   bash terraform/compute_engine/update_sync.sh --check   # only compare
#
# Run it from a clean checkout of the release being deployed. It:
#   1. uploads every sync/src/*.py, setup_cron.sh and requirements.txt to the
#      bucket, with a Terraform apply limited to those objects (a full apply
#      here would also blank the VM's api_url metadata);
#   2. pulls them onto the VM by name (the VM cannot list the bucket),
#      reinstalls requirements.txt if it changed, and reruns setup_cron.sh;
#   3. checks that every file on the VM has the same hash as here, and that
#      the crontab has the position sync, the executor and the valuation.
#
# --check skips 1 and 2: it only compares the VM with this checkout. Both
# modes refuse uncommitted changes in sync/.
#
# The VM is never recreated. Reads GCP_PROJECT_ID from the repository's .env,
# like deploy.sh.

set -euo pipefail

MODE="update"
case "${1:-}" in
  "") ;;
  --check) MODE="check" ;;
  *) echo "Usage: $0 [--check]" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
SYNC_DIR="${ROOT_DIR}/sync"

if [ -z "${GCP_PROJECT_ID:-}" ] && [ -f "${ROOT_DIR}/.env" ]; then
  GCP_PROJECT_ID="$(grep -E '^GCP_PROJECT_ID=' "${ROOT_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d '"'"'"' ')"
fi
PROJECT="${GCP_PROJECT_ID:?GCP_PROJECT_ID is not set (in the environment or .env)}"
BUCKET="trade-compass-tfstate-${PROJECT}"
INSTANCE="trade-compass"
ZONE="$(sed -nE 's/^[[:space:]]*zone[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' "${SCRIPT_DIR}/terraform.tfvars" 2>/dev/null || true)"
ZONE="${ZONE:-us-west1-b}"
REMOTE_DIR="/opt/trade-compass/sync"

# Everything the VM runs. The .py files import each other, so all must go.
PY_FILES=()
for f in "${SYNC_DIR}"/src/*.py; do PY_FILES+=("$(basename "${f}")"); done
FILES=("${PY_FILES[@]}" setup_cron.sh requirements.txt)

local_path() {
  case "$1" in
    *.py) echo "${SYNC_DIR}/src/$1" ;;
    *) echo "${SYNC_DIR}/$1" ;;
  esac
}

local_md5() {
  if command -v md5 >/dev/null; then md5 -q "$1"; else md5sum "$1" | cut -d' ' -f1; fi
}

echo "=== ${#PY_FILES[@]} .py files in sync/src: ${PY_FILES[*]}"

# Both modes compare the VM with a commit, never with work in progress.
if [ -n "$(git -C "${ROOT_DIR}" status --porcelain -- sync)" ]; then
  echo "sync/ has uncommitted changes; use a clean checkout." >&2
  exit 1
fi
echo "=== sync/ at $(git -C "${ROOT_DIR}" describe --tags --always)"

if [ "${MODE}" = "update" ]; then

  echo "=== 1. Upload to gs://${BUCKET}/sync (Terraform, bucket objects only)"
  cd "${SCRIPT_DIR}"
  terraform init -input=false -reconfigure \
    -backend-config="bucket=${BUCKET}" -backend-config="prefix=compute_engine" >/dev/null
  # Terraform asks before applying; check that the plan touches only
  # sync/ objects in the bucket.
  terraform apply \
    -var="gcp_project_id=${PROJECT}" -var="tfstate_bucket=${BUCKET}" \
    -target=google_storage_bucket_object.sync_main \
    -target=google_storage_bucket_object.sync_src \
    -target=google_storage_bucket_object.sync
  cd "${ROOT_DIR}"
fi

# Runs on the VM as root. Arguments: mode, bucket, then the file names.
# Prints "md5 name" for each file, then the crontab between markers.
read -r -d '' REMOTE <<'EOF' || true
set -euo pipefail
mode="$1"; bucket="$2"; shift 2
dir=/opt/trade-compass/sync
if [ "$mode" = "update" ]; then
  echo "=== 2. Pull onto the VM" >&2
  # Download everything first, then move it in: a failed download leaves the
  # files the cron jobs run untouched, never a new execute.py beside a
  # missing module. The staging directory is beside them, so each move is a
  # rename.
  stage="$(mktemp -d "$dir/.staging.XXXXXX")"
  trap 'rm -rf "$stage"' EXIT
  for f in "$@"; do
    gsutil -q cp "gs://$bucket/sync/$f" "$stage/$f" || { echo "MISSING in bucket: $f" >&2; exit 1; }
  done
  for f in "$@"; do mv -f "$stage/$f" "$dir/$f"; done
  chmod +x "$dir/setup_cron.sh"
  # Remember what was installed, not what was downloaded, so a failed install
  # is retried on the next run.
  installed="$dir/.requirements.installed"
  req="$(md5sum "$dir/requirements.txt" | cut -d' ' -f1)"
  if [ "$req" != "$(cat "$installed" 2>/dev/null || true)" ]; then
    echo "=== Installing requirements.txt" >&2
    /opt/trade-compass/venv/bin/pip install -q -r "$dir/requirements.txt" >&2
    echo "$req" > "$installed"
  fi
  echo "=== Reinstalling the cron jobs" >&2
  bash "$dir/setup_cron.sh" >&2
fi
for f in "$@"; do
  if [ -f "$dir/$f" ]; then echo "$(md5sum "$dir/$f" | cut -d' ' -f1) $f"; else echo "absent $f"; fi
done
echo "--- crontab"
crontab -l 2>/dev/null || true
EOF

echo "=== Connecting to ${INSTANCE} (${ZONE})"
OUTPUT="$(gcloud compute ssh "${INSTANCE}" --zone "${ZONE}" --project "${PROJECT}" \
  --command "sudo bash -s -- ${MODE} ${BUCKET} ${FILES[*]}" <<<"${REMOTE}")"

echo "=== 3. Compare the VM with this checkout"
failed=0
for f in "${FILES[@]}"; do
  remote="$(sed -n '/^--- crontab$/q;p' <<<"${OUTPUT}" | awk -v f="${f}" '$2 == f {print $1}')"
  if [ "${remote}" = "$(local_md5 "$(local_path "${f}")")" ]; then
    echo "  ok       ${f}"
  else
    echo "  DIFFERS  ${f} (VM: ${remote:-no output})"
    failed=1
  fi
done

# Active entries only: a commented-out job does not run.
CRON="$(sed -n '/^--- crontab$/,$p' <<<"${OUTPUT}" | tail -n +2 | grep -Ev '^[[:space:]]*(#|$)' || true)"
for script in main.py execute.py report.py; do
  n="$(grep -cF "${REMOTE_DIR}/${script}" <<<"${CRON}" || true)"
  if [ "${n}" -gt 0 ]; then
    echo "  ok       cron: ${n} line(s) for ${script}"
  else
    echo "  MISSING  cron: no line for ${script}"
    failed=1
  fi
done

if [ "${failed}" -ne 0 ]; then
  echo "The VM does not match this checkout." >&2
  [ "${MODE}" = "check" ] && echo "Run without --check to update it." >&2
  exit 1
fi
echo "The VM matches this checkout. Check the logs after the next session (#104)."
