#!/usr/bin/env bats
# A release reaches the VM: publish.sh uploads, pull_release.sh installs (#105).
#
# Both scripts run for real against a local "bucket" directory, with gsutil,
# gcloud, pip and crontab replaced by stubs on PATH. Nothing touches GCP or the
# machine's own crontab.
#
#   bats sync/tests

SYNC="$(cd "${BATS_TEST_DIRNAME}/.." && pwd)"

setup() {
  ROOT="${BATS_TEST_TMPDIR}"
  BUCKET_DIR="${ROOT}/bucket"
  VM_DIR="${ROOT}/vm"
  mkdir -p "${ROOT}/bin" "${ROOT}/venv/bin" "${BUCKET_DIR}" "${VM_DIR}"

  # gsutil -q cp gs://BUCKET/sync/NAME DEST
  stub gsutil <<'EOF'
src="${@: -2:1}"; dst="${@: -1}"
echo "gsutil ${src##*/}" >> "$CALLS"
cp "$BUCKET_DIR/${src##*/}" "$dst"
EOF
  # gcloud storage cp FILE... gs://BUCKET/sync/[NAME]
  stub gcloud <<'EOF'
shift 2; dest="${@: -1}"; set -- "${@:1:$#-1}"
for f in "$@"; do
  name="${dest##*/}"; [ -z "$name" ] && name="$(basename "$f")"
  echo "gcloud $name" >> "$CALLS"
  cp "$f" "$BUCKET_DIR/$name"
done
EOF
  stub crontab <<'EOF'
if [ "$1" = "-l" ]; then cat "$CRONTAB" 2>/dev/null; else cat > "$CRONTAB"; fi
EOF
  stub pip "${ROOT}/venv/bin" <<'EOF'
echo "pip $*" >> "$CALLS"
[ -f "$PIP_FAIL" ] && exit 1
exit 0
EOF

  export PATH="${ROOT}/bin:${PATH}"
  export BUCKET_DIR
  export CALLS="${ROOT}/calls"
  export CRONTAB="${ROOT}/crontab"
  export PIP_FAIL="${ROOT}/pip.fail"
  export SYNC_BUCKET="test-bucket"
  export SYNC_DIR="${VM_DIR}"
  export VENV="${ROOT}/venv"
  export PAPER_EXECUTOR_LOCK="${ROOT}/execute.lock"
}

# stub NAME [DIR]: an executable NAME in DIR (default the stub bin) from stdin.
stub() {
  local path="${2:-${ROOT}/bin}/$1"
  { echo '#!/bin/bash'; cat; } >"${path}"
  chmod +x "${path}"
}

publish() { bash "${SYNC}/publish.sh" test-bucket "${1:-v9.9.9}"; }
pull() { bash "${SYNC}/pull_release.sh" "$@"; }

md5_of() {
  if command -v md5sum >/dev/null; then md5sum "$1" | cut -d' ' -f1; else md5 -q "$1"; fi
}

# The calls the stubs saw since the last reset, then reset.
calls() { cat "${CALLS}" 2>/dev/null || true; rm -f "${CALLS}"; }

published_files() {
  { for f in "${SYNC}"/src/*.py; do basename "${f}"; done
    printf '%s\n' setup_cron.sh requirements.txt pull_release.sh; } | sort
}

# Every file in the VM directory with its MD5, to compare before and after.
snapshot() { (cd "${VM_DIR}" && for f in * .[!.]*; do [ -f "$f" ] && echo "$(md5_of "$f") $f"; done) || true; }

# The VM runs v1 and v2 is published.
install_old_release() {
  publish v1
  pull
  publish v2
  calls >/dev/null
}

# ── publish.sh ────────────────────────────────────────────────────────────────

@test "publish uploads every file, then the manifest last" {
  run publish
  [ "${status}" -eq 0 ]

  uploads="$(calls | cut -d' ' -f2)"
  [ "$(tail -n 1 <<<"${uploads}")" = "manifest.txt" ]
  [ "$(sed '$d' <<<"${uploads}" | sort)" = "$(published_files)" ]
}

@test "the manifest names the version and each file's MD5" {
  publish "v1.2.3@abc1234"
  manifest="${BUCKET_DIR}/manifest.txt"

  [ "$(head -n 1 "${manifest}")" = "version v1.2.3@abc1234" ]
  [ "$(tail -n +2 "${manifest}" | cut -d' ' -f2 | sort)" = "$(published_files)" ]
  grep -qx "$(md5_of "${SYNC}/src/fees.py") fees.py" "${manifest}"
  grep -qx "$(md5_of "${SYNC}/setup_cron.sh") setup_cron.sh" "${manifest}"
}

@test "a file that cannot be hashed stops the publish before any upload" {
  echo 'exit 1' | stub md5sum
  echo 'exit 1' | stub md5
  run publish
  [ "${status}" -ne 0 ]
  [ -z "$(calls)" ]
}

# ── pull_release.sh ───────────────────────────────────────────────────────────

@test "a new release is installed with its cron jobs" {
  publish v9.9.9
  run pull
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"Installed sync v9.9.9"* ]]

  while read -r name; do
    [ "$(md5_of "${VM_DIR}/${name}")" = "$(md5_of "${BUCKET_DIR}/${name}")" ]
  done < <(published_files)
  cmp "${VM_DIR}/.manifest" "${BUCKET_DIR}/manifest.txt"
  calls | grep -q '^pip install'

  for script in main.py execute.py report.py pull_release.sh; do
    grep -qF "/opt/trade-compass/sync/${script}" "${CRONTAB}"
  done
  [ -z "$(ls -d "${VM_DIR}"/.staging.* 2>/dev/null)" ]
}

@test "an installed release is left alone, quietly" {
  publish
  pull
  calls >/dev/null

  run pull
  [ "${status}" -eq 0 ]
  [ -z "${output}" ]
  [ "$(calls)" = "gsutil manifest.txt" ] # read the manifest, nothing else
}

@test "--force reinstalls the same release" {
  publish
  pull
  echo damaged >"${VM_DIR}/fees.py"

  run pull --force
  [ "${status}" -eq 0 ]
  [ "$(md5_of "${VM_DIR}/fees.py")" = "$(md5_of "${SYNC}/src/fees.py")" ]
}

@test "unchanged requirements are not reinstalled" {
  publish v1
  pull
  publish v2
  calls >/dev/null

  run pull
  [ "${status}" -eq 0 ]
  [ -z "$(calls | grep '^pip')" ]
}

@test "a file missing from the bucket changes nothing" {
  install_old_release
  before="$(snapshot)"
  rm "${BUCKET_DIR}/fees.py"

  run pull
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"Missing in the bucket: fees.py"* ]]
  [ "$(snapshot)" = "${before}" ]
  [ -z "$(ls -d "${VM_DIR}"/.staging.* 2>/dev/null)" ]
}

@test "a file that does not match the manifest changes nothing" {
  install_old_release
  before="$(snapshot)"
  echo "half uploaded" >"${BUCKET_DIR}/execute.py"

  run pull
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"MD5 mismatch for execute.py"* ]]
  [ "$(snapshot)" = "${before}" ]
}

@test "a failed install changes nothing and is retried on the next run" {
  publish v1
  touch "${PIP_FAIL}"
  run pull
  [ "${status}" -ne 0 ]
  [ ! -e "${VM_DIR}/.manifest" ]
  [ ! -e "${VM_DIR}/fees.py" ] # nothing swapped in

  rm "${PIP_FAIL}"
  calls >/dev/null
  run pull
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"Installed sync v1"* ]]
  calls | grep -q '^pip install'
}

@test "a manifest naming a path instead of a file is refused" {
  publish
  cp "${BUCKET_DIR}/manifest.txt" "${ROOT}/good-manifest"
  for bad in "../escape.py" "sub/dir.py" ".hidden" "-rf"; do
    { cat "${ROOT}/good-manifest"; echo "00000000000000000000000000000000 ${bad}"; } \
      >"${BUCKET_DIR}/manifest.txt"

    run pull
    [ "${status}" -ne 0 ]
    [[ "${output}" == *"Bad manifest line"* ]]
    [ ! -e "${VM_DIR}/.manifest" ]
  done
}
