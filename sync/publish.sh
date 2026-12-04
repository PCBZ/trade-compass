#!/bin/bash
# Publish this checkout's sync code to the bucket the VM installs from (#105).
#
#   bash sync/publish.sh BUCKET [VERSION]
#
# Uploads every src/*.py, setup_cron.sh, requirements.txt and pull_release.sh
# to gs://BUCKET/sync/, then a manifest naming each file with its MD5 and the
# version. The manifest goes last, so it never names a file that is not there
# yet. The VM's pull_release.sh installs whatever the manifest names.
#
# A release runs this from deploy.yml; update_sync.sh runs it by hand.

set -euo pipefail

BUCKET="${1:?Usage: publish.sh BUCKET [VERSION]}"
SYNC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERSION="${2:-$(git -C "${SYNC_DIR}" describe --tags --always --dirty)}"

cd "${SYNC_DIR}"
FILES=(src/*.py setup_cron.sh requirements.txt pull_release.sh)

md5_of() {
  if command -v md5sum >/dev/null; then md5sum "$1" | cut -d' ' -f1; else md5 -q "$1"; fi
}

MANIFEST="$(mktemp)"
trap 'rm -f "${MANIFEST}"' EXIT
echo "version ${VERSION}" >"${MANIFEST}"
for f in "${FILES[@]}"; do
  # Assigned first: inside echo's arguments a failed hash would not stop the
  # script, and the manifest would get an empty checksum.
  sum="$(md5_of "${f}")"
  echo "${sum} $(basename "${f}")" >>"${MANIFEST}"
done

echo "Publishing sync ${VERSION} to gs://${BUCKET}/sync/ (${#FILES[@]} files)"
gcloud storage cp "${FILES[@]}" "gs://${BUCKET}/sync/"
gcloud storage cp "${MANIFEST}" "gs://${BUCKET}/sync/manifest.txt"
cat "${MANIFEST}"
