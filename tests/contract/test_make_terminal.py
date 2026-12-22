"""日常の make 操作で、実行コマンドが結果や案内に混ざらないことを確かめる。"""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _make(directory, *args):
    return subprocess.run(["make", *args], cwd=directory, env={"PATH": "/usr/bin:/bin"},
                          check=False, capture_output=True, text=True, timeout=10)


def test_make_help_keeps_maintenance_and_development_commands_discoverable():
    quick = _make(ROOT)
    full = _make(ROOT, "help", "VERBOSE=1")
    assert quick.returncode == full.returncode == 0
    assert "make status" in quick.stdout and "make help-all" in quick.stdout
    assert "make gate-slice" not in quick.stdout
    assert "make gate-slice" in full.stdout and "make backup-check" in full.stdout
    assert "make ocr-retry" in full.stdout and "make restart-web" in full.stdout
    logs = _make(ROOT, "-n", "logs", "help")
    assert logs.returncode == 0 and logs.stdout.count("./sherpactl logs") == 1
    assert "Slouch — make の使い方" not in logs.stdout


def test_make_display_keeps_results_warnings_and_failures(tmp_path):
    (tmp_path / "Makefile").write_bytes((ROOT / "Makefile").read_bytes())
    for name in ("scripts/status.sh", "scripts/ingest_status.sh", "sherpactl", "scripts/ocr/ocr-retry.sh"):
        fake = tmp_path / name
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text('#!/bin/sh\necho "結果 $VERBOSE"\necho "警告" >&2\nexit "${CODE:-0}"\n')
        fake.chmod(0o755)
    for target in ("status", "ingest-status", "doctor", "logs", "ocr-retry"):
        result = _make(tmp_path, target, "VERBOSE=1")
        assert result.returncode == 0 and result.stdout == "結果 1\n"
        assert "警告" in result.stderr
    failed = _make(tmp_path, "ocr-retry", "WORLD=sample", "CODE=7")
    assert failed.returncode != 0 and "警告" in failed.stderr
    assert "WORLD=sample" not in failed.stdout
    missing = _make(tmp_path, "backup-check")
    assert missing.returncode != 0 and "使い方: make backup-check" in missing.stdout


@pytest.mark.slow
def test_detail_names_preserve_the_existing_commands(tmp_path):
    (tmp_path / "Makefile").write_bytes((ROOT / "Makefile").read_bytes())
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("start", "status", "stop"):
        fake = scripts / f"{name}.sh"
        fake.write_text('#!/bin/sh\necho "$0 $VERBOSE $LAN $*"\n')
        fake.chmod(0o755)
    for cmd in ("start", "status", "restart", "restart-web", "restart-worker", "help"):
        alias = "help-all" if cmd == "help" else cmd + "-full"
        old = _make(tmp_path, cmd, "VERBOSE=1", "LAN=1")
        new = _make(tmp_path, alias, "LAN=1")
        assert old.returncode == new.returncode == 0
        assert old.stdout == new.stdout
        assert _make(tmp_path, "-n", "logs", alias).returncode != 0
    assert _make(tmp_path, "status-full", "start").stdout.splitlines() == [
        "./scripts/status.sh 1  ", "./scripts/start.sh   ",
    ]


def test_check_only_names_cannot_be_switched_to_writes():
    plan = _make(ROOT, "-n", "backup-plan", "ARGS=--stop")
    assert plan.returncode == 0 and plan.stdout.strip() == "./scripts/backup.sh --dry-run"
    check = _make(ROOT, "-n", "ocr-cache-check", "FROM=sample.gz", "CHECK=0")
    assert check.returncode == 0 and 'CHECK=1 ./scripts/ocr/ocr-cache.sh import' in check.stdout
    assert _make(ROOT, "ocr-cache-check").returncode != 0
    help_text = _make(ROOT, "-n", "upgrade-help", "ARGS=external")
    assert help_text.returncode == 0 and help_text.stdout.strip().endswith("upgrade_check.py --help")
