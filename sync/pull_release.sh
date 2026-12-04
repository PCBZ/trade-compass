#!/bin/bash
# Install the sync release the bucket's manifest names, unless it is already
# installed (#105). Runs on the VM as root: cron every 10 minutes (see
# setup_cron.sh), and update_sync.sh over SSH.
#
#   bash pull_release.sh           # install if the manifest changed
#   bash pull_release.sh --force   # reinstall even if it did not
#
# A release uploads the files, then the manifest (publish.sh). This script:
#   1. reads the manifest; if it matches the installed one, stops quietly;
#   2. downloads every file it names into a staging directory and checks each
#      MD5, so nothing is swapped in until the whole release is there;
#   3. installs the staged requirements.txt if it changed, before touching the
#      live files, so a failed install leaves the old release running;
#   4. holding the executor's lock, so no executor run starts half-updated,
#      moves the files in and reruns setup_cron.sh;
#   5. records the manifest as installed, last, so any failure above is
#      retried on the next run.

set -euo pipefail

FORCE=0
case "${1:-}" in
  "") ;;
  --force) FORCE=1 ;;
  *) echo "Usage: $0 [--force]" >&2; exit 2 ;;
esac

DIR="${SYNC_DIR:-/opt/trade-compass/sync}"
VENV="${VENV:-/opt/trade-compass/venv}"
LOCK="${PAPER_EXECUTOR_LOCK:-/tmp/trade-compass-execute.lock}"
if [ -z "${SYNC_BUCKET:-}" ]; then
  SYNC_BUCKET="$(curl -sf -H "Metadata-Flavor: Google" \
    http://metadata.google.internal/computeMetadata/v1/instance/attributes/trade-compass-sync-bucket)"
fi
SRC="gs://${SYNC_BUCKET}/sync"
INSTALLED="${DIR}/.manifest"

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S') $*"; }

STAGE="$(mktemp -d "${DIR}/.staging.XXXXXX")"
trap 'rm -rf "${STAGE}"' EXIT

gsutil -q cp "${SRC}/manifest.txt" "${STAGE}/manifest.txt"
if [ "${FORCE}" -eq 0 ] && cmp -s "${STAGE}/manifest.txt" "${INSTALLED}"; then
  exit 0
fi

VERSION="$(sed -n 's/^version //p' "${STAGE}/manifest.txt")"
log "Installing sync ${VERSION:-(no version)}"

# The file list, checked: plain names only, so the manifest cannot write
# outside the sync directory.
NAMES=()
while read -r sum name; do
  [ "${sum}" = "version" ] && continue
  if ! [[ "${name}" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ && "${sum}" =~ ^[0-9a-f]{32}$ ]]; then
    log "Bad manifest line: ${sum} ${name}"
    exit 1
  fi
  NAMES+=("${name}")
done <"${STAGE}/manifest.txt"
if [ "${#NAMES[@]}" -eq 0 ]; then
  log "The manifest names no files"
  exit 1
fi

for name in "${NAMES[@]}"; do
  gsutil -q cp "${SRC}/${name}" "${STAGE}/${name}" || { log "Missing in the bucket: ${name}"; exit 1; }
  want="$(awk -v n="${name}" '$2 == n {print $1}' "${STAGE}/manifest.txt")"
  got="$(md5sum "${STAGE}/${name}" | cut -d' ' -f1)"
  if [ "${got}" != "${want}" ]; then
    log "MD5 mismatch for ${name}: manifest ${want}, bucket ${got}"
    exit 1
  fi
done

# Requirements first, from the staged file: a failed install exits with the
# old release untouched, and a slow one does not hold the executor's lock.
# What was installed is remembered, not what was downloaded, so a failed
# install is retried on the next run.
if [ -f "${STAGE}/requirements.txt" ]; then
  req="$(md5sum "${STAGE}/requirements.txt" | cut -d' ' -f1)"
  if [ "${req}" != "$(cat "${DIR}/.requirements.installed" 2>/dev/null || true)" ]; then
    log "Installing requirements.txt"
    "${VENV}/bin/pip" install -q -r "${STAGE}/requirements.txt"
    echo "${req}" >"${DIR}/.requirements.installed"
  fi
fi

# Swap under the executor's lock. The executor skips a tick while it is held,
# which is harmless; flock is absent only off the VM (tests).
if command -v flock >/dev/null; then
  exec 8>"${LOCK}"
  flock -w 300 8 || { log "The executor's lock is held; retrying next run"; exit 1; }
fi
for name in "${NAMES[@]}"; do
  mv -f "${STAGE}/${name}" "${DIR}/${name}"
done
chmod +x "${DIR}"/*.sh

bash "${DIR}/setup_cron.sh" >/dev/null

mv -f "${STAGE}/manifest.txt" "${INSTALLED}"
log "Installed sync ${VERSION:-(no version)}: ${NAMES[*]}"
