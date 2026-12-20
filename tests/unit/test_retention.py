"""運用コマンドの読み取り範囲とログの清掃候補。"""
import json
import os
import subprocess
import sys
from pathlib import Path

from sherpa import log_setup, retention


def test_retention_cli_without_database(tmp_path):
    users = tmp_path / "users"
    ws = users / "sample" / "workspace"
    derived = tmp_path / "derived"
    run = tmp_path / "run"
    for root in (ws / "authoring" / "run-test", ws / ".codexhome-test", ws / ".codex-sessions" / "12",
                 ws / "files", ws / "outputs", derived / "abc" / "semantic", derived / "abc" / "_conv_cache",
                 derived / ".publication-b" / "abc" / "_legacy_cache", run):
        root.mkdir(parents=True)
        (root / "sensitive.log").write_bytes(b"sample")
    os.utime(ws / "authoring" / "run-test", (1, 1))
    (derived / "linked").symlink_to(ws)
    (derived / "abc" / "semantic" / "linked").symlink_to(ws)
    env = dict(os.environ, SHERPA_PG_DSN=f"host={tmp_path}/absent", SHERPA_USERS_DIR=str(users),
               SHERPA_DERIVED_DIR=str(derived), RUN_DIR=str(run), PYTHON_BIN=sys.executable)
    cmd = Path(__file__).resolve().parents[2] / "sherpactl"
    before = sorted(tmp_path.rglob("*"))
    proc = subprocess.run([cmd, "retention"], env=env, capture_output=True, text=True, timeout=15, check=True)
    data = json.loads(proc.stdout)
    assert data["total_bytes"] == 42 and data["candidate_bytes"] == 0
    assert data["dry_run"] and data["session_days"] is None
    assert "sample" not in proc.stdout and "sensitive" not in proc.stdout
    groups = data["groups"]
    assert groups["会話"]["設定不明"]["count"] == 1
    assert groups["一時作業"]["期限超過・稼働不明"]["count"] == 1
    assert set(groups) == {"会話", "一時作業", "一時ホーム", "ログ", "semantic", "_conv_cache", "_legacy_cache"}
    assert all(row["bytes"] == 6 for reasons in groups.values() for row in reasons.values())
    assert sorted(tmp_path.rglob("*")) == before
    assert subprocess.run([cmd, "retention", "--apply"], env=env, capture_output=True, timeout=15, check=False).returncode == 2


def test_log_candidates_match_pruning(tmp_path, monkeypatch):
    monkeypatch.setattr(log_setup, "_LOG_KEEP", 1)
    monkeypatch.setattr(log_setup, "_TOTAL_MAX_BYTES", 1)
    for name in ("api.log", "api-20260101-000001.log", "api-20260101-000002.log",
                 "usage-20260101-000001.log", "audit-20260101-000001.log"):
        (tmp_path / name).write_bytes(b"123")
    (tmp_path / "api-20260101-000003.log").symlink_to(tmp_path / "api.log")
    (tmp_path / "api-20260101-000004.log").hardlink_to(tmp_path / "usage-20260101-000001.log")
    inv = retention.Inventory()
    inv.logs(tmp_path)
    assert inv.groups["ログ"]["削除候補（世代数）"]["bytes"] == 3
    assert inv.groups["ログ"]["削除候補（容量）"]["bytes"] == 3
    assert len(list(tmp_path.iterdir())) == 7
    log_setup._prune_family(tmp_path / "api.log", 1)
    assert not (tmp_path / "api-20260101-000001.log").exists()
    log_setup.prune_run_dir_total(tmp_path)
    assert not (tmp_path / "api-20260101-000002.log").exists()
    assert len(list(tmp_path.iterdir())) == 5


def test_log_pruning_rejects_linked_ancestor(tmp_path):
    root = tmp_path / "root"
    run = root / "run"
    run.mkdir(parents=True)
    archive = run / "api-20260101-000001.log"
    archive.write_bytes(b"keep")
    link = tmp_path / "link"
    link.symlink_to(root)
    log_setup.prune_run_dir_total(link / "run", limit=0)
    log_setup._prune_family(link / "run" / "api.log", 0)
    assert archive.read_bytes() == b"keep"


def test_protected_logs_do_not_displace_other_archives(tmp_path, monkeypatch):
    monkeypatch.setattr(log_setup, "_TOTAL_MAX_BYTES", 10)
    archive = tmp_path / "api-20260101-000001.log"
    archive.write_bytes(b"log")
    (tmp_path / "usage-20260101-000001.log").write_bytes(b"x" * 20)
    inv = retention.Inventory()
    inv.logs(tmp_path)
    assert inv.groups["ログ"]["保持範囲内"]["bytes"] == 3
    log_setup.prune_run_dir_total(tmp_path)
    assert archive.read_bytes() == b"log"
