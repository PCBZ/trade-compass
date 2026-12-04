#!/bin/bash
# Deliver the sync code in this checkout to the VM by hand, and check it.
#
#   bash terraform/compute_engine/update_sync.sh           # publish and install
#   bash terraform/compute_engine/update_sync.sh --check   # only compare
#
# A release does this by itself (#105): it publishes the sync code to the
# bucket, and the VM's pull_release.sh installs it within 10 minutes. Run this
# to install that release check on a new VM, to deliver a checkout without a
# release, or to see what the VM runs. It:
#   1. publishes every sync/src/*.py, setup_cron.sh, requirements.txt and
#      pull_release.sh to the bucket, with a manifest (sync/publish.sh);
#   2. over SSH, fetches pull_release.sh and runs it with --force: it installs
#      the manifest's files, requirements.txt if it changed, and the cron jobs;
#   3. checks that every file on the VM has the same hash as here, and that
#      the crontab has the position sync, the executor, the valuation and the
#      release check.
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

# Everything the VM runs, as publish.sh uploads it.
PY_FILES=()
for f in "${SYNC_DIR}"/src/*.py; do PY_FILES+=("$(basename "${f}")"); done
FILES=("${PY_FILES[@]}" setup_cron.sh requirements.txt pull_release.sh)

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
  echo "=== 1. Publish to gs://${BUCKET}/sync"
  bash "${SYNC_DIR}/publish.sh" "${BUCKET}"
fi

# Runs on the VM as root. Arguments: mode, bucket, then the file names.
# Prints "md5 name" for each file, the installed release, then the crontab.
read -r -d '' REMOTE <<'EOF' || true
set -euo pipefail
mode="$1"; bucket="$2"; shift 2
dir=/opt/trade-compass/sync
if [ "$mode" = "update" ]; then
  echo "=== 2. Install on the VM" >&2
  gsutil -q cp "gs://$bucket/sync/pull_release.sh" "$dir/.pull_release.sh.new"
  mv -f "$dir/.pull_release.sh.new" "$dir/pull_release.sh"
  SYNC_BUCKET="$bucket" bash "$dir/pull_release.sh" --force >&2
fi
for f in "$@"; do
  if [ -f "$dir/$f" ]; then echo "$(md5sum "$dir/$f" | cut -d' ' -f1) $f"; else echo "absent $f"; fi
done
echo "installed $(sed -n 's/^version //p' "$dir/.manifest" 2>/dev/null || true)"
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
INSTALLED="$(sed -n 's/^installed //p' <<<"${OUTPUT}")"
echo "  release  ${INSTALLED:-none recorded by pull_release.sh}"

# Active entries only: a commented-out job does not run.
CRON="$(sed -n '/^--- crontab$/,$p' <<<"${OUTPUT}" | tail -n +2 | grep -Ev '^[[:space:]]*(#|$)' || true)"
for script in main.py execute.py report.py pull_release.sh; do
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
echo "The VM matches this checkout."
