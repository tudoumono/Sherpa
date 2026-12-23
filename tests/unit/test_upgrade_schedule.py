"""予約から配布版の更新まで。at とサービス操作は専用の一時領域で代替する。"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta

import pytest
from test_upgrade_flow import ROOT, build, installer, invoke, make_kit, package_zip, source, FAKE_INSTALLER

from scripts.lib.upgrade_archive import unpack

pytestmark = pytest.mark.slow


@pytest.fixture
def scheduled(tmp_path, monkeypatch):
    (tmp_path / "empty.env").touch()
    (tmp_path / "fake.sh").write_text(FAKE_INSTALLER)
    installer(tmp_path / "slouch-install.pyz")
    kit = make_kit(tmp_path)
    for version, code in (("0.20.27", "one"), ("0.20.28", "two")):
        src = source(tmp_path, version, code, "docs")
        shutil.copy2(ROOT / "scripts/lib/upgrade_schedule.py", src / "scripts/lib")
        kind = "full" if code == "one" else "app"
        archive = package_zip(build(tmp_path, src, kit, kind, version))
        if kind == "full":
            invoke(tmp_path, archive, "--install", "Sherpa")
    root = tmp_path / "Sherpa"
    (root / "updates").mkdir()
    for path in (archive, Path(str(archive) + ".sha256")):
        shutil.copy2(path, root / "updates")
    (root / ".env").write_text("LOCAL=1\n")
    (root / "data/users").mkdir()
    (root / "data/users/private").touch()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool, script in {
        "at": '''if [ "$1" = -c ]; then cat data/job; exit; fi
test -z "$EXAMPLE_SECRET" || exit 1
test "$1" = -t || exit 2
cat > data/job
echo "job 12 at time" >&2''',
        "atrm": 'test "$1" = 12 && mv data/job data/cancelled',
        "atq": 'if test -f data/job; then echo "12 time"; fi',
        "pgrep": 'test "$2" = atd',
        "docker": 'test ! -e "$FAKE_ROOT/denied"',
    }.items():
        path = bindir / tool
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("EXAMPLE_SECRET", "not-forwarded")
    return root


def reserve(root, *args, ok=True):
    date = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    return invoke(root.parent, "make", "upgrade-at", f"TIME={date}", *args, ok=ok)


def fire(root, *, ok=True, age=1):
    path = root / "data/run/upgrade-schedule.json"
    state = json.loads(path.read_text())
    state["when"] = int(time.time()) - age
    path.write_text(json.dumps(state))
    env = dict(os.environ, SHERPA_INSTALL_PLATFORM="linux_x86_64", FAKE_ROOT=str(root),
               SHERPA_SYSTEMD_RUN_DIR=str(root.parent / "no-systemd"))
    result = subprocess.run(["sh", "data/job"], cwd=root, env=env, timeout=45)
    assert (result.returncode == 0) == ok, (root / "data/run/upgrade.log").read_text()
    return invoke(root.parent, "make", "upgrade-status")


def test_reserve_status_cancel(scheduled):
    root = scheduled
    assert "予約中" in reserve(root)
    assert json.loads((root / "data/run/upgrade-schedule.json").read_text())["restart"] is True
    assert "予約済み" in reserve(root, ok=False)
    assert "予約中" in invoke(root.parent, "make", "upgrade-status")
    assert "取り消し" in invoke(root.parent, "make", "upgrade-cancel")
    assert not (root / "data/job").exists()
    (root / "data/cancelled").rename(root / "data/job")
    assert "取り消し済み" in fire(root)
    assert not (root / "data/order").exists()


def test_app_only_backup(scheduled):
    root = scheduled
    reserve(root, "BACKUP=app")
    assert "完了" in fire(root)
    assert (root / "app.py").read_text() == "two"
    assert (root / "data/order").read_text().splitlines() == ["stop"]
    backup, = (root / "data/backups").glob("*.tar.gz")
    old = unpack(backup, root.parent / "restored")
    assert (old / "app.py").read_text() == "one"
    for name in ("data", ".env", "dist/offline-kit", "updates", ".venv", "tools/codex"):
        assert not (old / name).exists()
    assert "同じ配布物" in reserve(root)


def test_reservation_rejects_replaced_pair(scheduled):
    root = scheduled
    reserve(root)
    archive, = (root / "updates").glob("*.zip")
    archive.write_bytes(b"other")
    Path(str(archive) + ".sha256").write_text(f"{hashlib.sha256(b'other').hexdigest()}  {archive.name}\n")
    assert "失敗" in fire(root, ok=False)
    assert "予約後" in (root / "data/run/upgrade.log").read_text()
    assert not (root / "data/order").exists()


def test_late_and_unattended_checks(scheduled):
    root = scheduled
    (root / "denied").touch()
    assert "sudo" in reserve(root, ok=False)
    (root / "denied").unlink()
    assert "予約中" in reserve(root)
    assert "失敗" in fire(root, age=301, ok=False)
    assert not (root / "data/order").exists()


def test_default_no_backup(scheduled):
    root = scheduled
    reserve(root)
    assert "完了" in fire(root)
    assert not (root / "data/backups").exists()
    assert (root / "data/order").read_text().splitlines() == ["stop"]


def test_manual_check_blocks_job_without_leaving_pending(scheduled):
    root = scheduled
    reserve(root)
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert "失敗" in fire(root, ok=False)
    finally:
        os.close(fd)
    assert not (root / "data/order").exists()
    assert "予約中" in reserve(root)


@pytest.mark.parametrize("failure,order", [
    ("backup", ["stop", "backup", "start"]),
    ("stop", ["stop"]),
    ("partial", ["stop", "start"]),
])
def test_scheduled_failure_before_replace(scheduled, monkeypatch, failure, order):
    root = scheduled
    reserve(root, "BACKUP=1")
    if failure == "partial":
        wrapper = root.parent / "bin/make"
        wrapper.write_text(f'#!/bin/sh\n{shutil.which("make")} "$@" || exit 1\n[ "$1" != stop ]\n')
        wrapper.chmod(0o755)
    monkeypatch.setenv("FAIL", failure)
    monkeypatch.setenv("APP_PROC_NEEDLE", "sample-api")
    api = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "sample-api",
                            "--host", "127.0.0.1", "--port", "8011"])
    try:
        (root / "data/run/api.pid").write_text(str(api.pid))
        assert "失敗" in fire(root, ok=False)
    finally:
        api.terminate()
        api.wait()
    assert (root / "data/order").read_text().splitlines() == order
    assert (root / "app.py").read_text() == "one"
    assert not (root / "data/.installing").exists()
