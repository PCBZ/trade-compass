"""A release reaches the VM: publish.sh uploads, pull_release.sh installs (#105).

Both scripts run for real against a local "bucket" directory, with gsutil,
gcloud, pip and crontab replaced by stubs on PATH. Nothing touches GCP or the
machine's own crontab.
"""

import hashlib
import os
import stat
import subprocess
from pathlib import Path

import pytest

SYNC = Path(__file__).resolve().parents[1]
PUBLISH = SYNC / "publish.sh"
PULL = SYNC / "pull_release.sh"

_STUBS = {
    # gsutil -q cp gs://BUCKET/sync/NAME DEST
    "gsutil": """#!/bin/bash
src="${@: -2:1}"; dst="${@: -1}"
echo "gsutil ${src##*/}" >> "$CALLS"
cp "$BUCKET_DIR/${src##*/}" "$dst"
""",
    # gcloud storage cp FILE... gs://BUCKET/sync/[NAME]
    "gcloud": """#!/bin/bash
shift 2; dest="${@: -1}"; set -- "${@:1:$#-1}"
for f in "$@"; do
  name="${dest##*/}"; [ -z "$name" ] && name="$(basename "$f")"
  echo "gcloud $name" >> "$CALLS"
  cp "$f" "$BUCKET_DIR/$name"
done
""",
    "pip": """#!/bin/bash
echo "pip $*" >> "$CALLS"
[ -f "$PIP_FAIL" ] && exit 1
exit 0
""",
    "crontab": """#!/bin/bash
if [ "$1" = "-l" ]; then cat "$CRONTAB" 2>/dev/null; else cat > "$CRONTAB"; fi
""",
}


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


@pytest.fixture
def vm(tmp_path):
    """A fake bucket and VM sync directory, and a runner for both scripts."""
    stubs = tmp_path / "bin"
    venv_bin = tmp_path / "venv" / "bin"
    for d in (stubs, venv_bin, tmp_path / "bucket", tmp_path / "vm"):
        d.mkdir(parents=True)
    for name, body in _STUBS.items():
        target = venv_bin / name if name == "pip" else stubs / name
        target.write_text(body)
        target.chmod(target.stat().st_mode | stat.S_IEXEC)

    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "BUCKET_DIR": str(tmp_path / "bucket"),
        "CALLS": str(tmp_path / "calls"),
        "CRONTAB": str(tmp_path / "crontab"),
        "PIP_FAIL": str(tmp_path / "pip.fail"),
        "SYNC_BUCKET": "test-bucket",
        "SYNC_DIR": str(tmp_path / "vm"),
        "VENV": str(tmp_path / "venv"),
        "PAPER_EXECUTOR_LOCK": str(tmp_path / "execute.lock"),
    }

    class VM:
        root = tmp_path
        bucket = tmp_path / "bucket"
        dir = tmp_path / "vm"

        def publish(self, version="v9.9.9"):
            return subprocess.run(
                ["bash", str(PUBLISH), "test-bucket", version],
                env=env,
                capture_output=True,
                text=True,
            )

        def pull(self, *args):
            return subprocess.run(
                ["bash", str(PULL), *args], env=env, capture_output=True, text=True
            )

        def calls(self):
            path = tmp_path / "calls"
            lines = path.read_text().splitlines() if path.exists() else []
            path.unlink(missing_ok=True)
            return lines

        def crontab(self):
            return (tmp_path / "crontab").read_text()

    return VM()


def _published_files():
    return sorted(
        [p.name for p in (SYNC / "src").glob("*.py")]
        + ["setup_cron.sh", "requirements.txt", "pull_release.sh"]
    )


# ── publish.sh ────────────────────────────────────────────────────────────────


def test_publish_uploads_every_file_then_the_manifest_last(vm):
    result = vm.publish()
    assert result.returncode == 0, result.stderr

    uploads = [c.split()[1] for c in vm.calls()]
    assert sorted(uploads[:-1]) == _published_files()
    assert uploads[-1] == "manifest.txt"


def test_the_manifest_names_the_version_and_each_files_md5(vm):
    vm.publish("v1.2.3@abc1234")
    lines = (vm.bucket / "manifest.txt").read_text().splitlines()

    assert lines[0] == "version v1.2.3@abc1234"
    entries = dict(reversed(line.split()) for line in lines[1:])
    assert sorted(entries) == _published_files()
    assert entries["fees.py"] == _md5(SYNC / "src" / "fees.py")
    assert entries["setup_cron.sh"] == _md5(SYNC / "setup_cron.sh")


# ── pull_release.sh ───────────────────────────────────────────────────────────


def test_a_new_release_is_installed_with_its_cron_jobs(vm):
    vm.publish("v9.9.9")
    result = vm.pull()
    assert result.returncode == 0, result.stderr

    for name in _published_files():
        assert _md5(vm.dir / name) == _md5(vm.bucket / name), name
    assert (vm.dir / ".manifest").read_text() == (
        vm.bucket / "manifest.txt"
    ).read_text()
    assert "Installed sync v9.9.9" in result.stdout
    assert any(c.startswith("pip install") for c in vm.calls())

    cron = vm.crontab()
    for script in ("main.py", "execute.py", "report.py", "pull_release.sh"):
        assert f"/opt/trade-compass/sync/{script}" in cron, script
    assert not list(vm.dir.glob(".staging.*"))


def test_an_installed_release_is_left_alone_quietly(vm):
    vm.publish()
    vm.pull()
    vm.calls()

    result = vm.pull()
    assert result.returncode == 0
    assert result.stdout == ""
    assert vm.calls() == ["gsutil manifest.txt"]  # read the manifest, nothing else


def test_force_reinstalls_the_same_release(vm):
    vm.publish()
    vm.pull()
    (vm.dir / "fees.py").write_text("damaged")

    assert vm.pull("--force").returncode == 0
    assert _md5(vm.dir / "fees.py") == _md5(SYNC / "src" / "fees.py")


def test_unchanged_requirements_are_not_reinstalled(vm):
    vm.publish("v1")
    vm.pull()
    vm.calls()

    vm.publish("v2")
    vm.calls()
    assert vm.pull().returncode == 0
    assert not any(c.startswith("pip") for c in vm.calls())


def _install_old_release(vm):
    """The VM runs v1; return what its sync directory holds."""
    vm.publish("v1")
    vm.pull()
    vm.publish("v2")
    vm.calls()
    return {p.name: p.read_bytes() for p in vm.dir.iterdir() if p.is_file()}


def test_a_file_missing_from_the_bucket_changes_nothing(vm):
    before = _install_old_release(vm)
    (vm.bucket / "fees.py").unlink()

    result = vm.pull()
    assert result.returncode != 0
    assert "Missing in the bucket: fees.py" in result.stdout
    assert {p.name: p.read_bytes() for p in vm.dir.iterdir() if p.is_file()} == before
    assert not list(vm.dir.glob(".staging.*"))


def test_a_file_that_does_not_match_the_manifest_changes_nothing(vm):
    before = _install_old_release(vm)
    (vm.bucket / "execute.py").write_text("half uploaded")

    result = vm.pull()
    assert result.returncode != 0
    assert "MD5 mismatch for execute.py" in result.stdout
    assert {p.name: p.read_bytes() for p in vm.dir.iterdir() if p.is_file()} == before


def test_a_failed_install_is_retried_on_the_next_run(vm):
    vm.publish("v1")
    (vm.root / "pip.fail").touch()
    assert vm.pull().returncode != 0
    assert not (vm.dir / ".manifest").exists()

    (vm.root / "pip.fail").unlink()
    vm.calls()
    result = vm.pull()
    assert result.returncode == 0, result.stdout
    assert any(c.startswith("pip install") for c in vm.calls())
    assert "Installed sync v1" in result.stdout


@pytest.mark.parametrize("bad", ["../escape.py", "sub/dir.py", ".hidden", "-rf"])
def test_a_manifest_naming_a_path_is_refused(vm, bad):
    vm.publish()
    manifest = vm.bucket / "manifest.txt"
    manifest.write_text(manifest.read_text() + f"{'0' * 32} {bad}\n")

    result = vm.pull()
    assert result.returncode != 0
    assert "Bad manifest line" in result.stdout
    assert not (vm.dir / ".manifest").exists()
