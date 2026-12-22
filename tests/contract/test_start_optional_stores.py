"""Web 起動のストア確認と遅いワーカーを外部接続なしで確かめる。"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _script(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + content)
    path.chmod(0o755)


@pytest.fixture
def start(tmp_path):
    for rel in ("scripts/install/bootstrap.sh", "scripts/lib/portable_tools.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    (tmp_path / ".env").touch()
    _script(tmp_path / "scripts/lib/run-common.sh", """
sherpa_source_dotenv() { :; }
sherpa_compose() {
  echo "$*" >> calls
  case "$1" in
    ps) printf '%s\n' postgres elasticsearch ;;
    exec) [ "$FAIL" != pg ] ;;
    up) [ "${!#}" != "$FAIL" ] ;;
    *) return 1 ;;
  esac
}
""")
    _script(tmp_path / "curl", """
echo "$*" >> calls
case "$FAIL:$*" in
  hang:*) exec sleep 20 ;;
  both:*|es:*9200|graph:*7474) exit 7 ;;
esac
""")
    _script(tmp_path / "scripts/ocr/ocr-up.sh", """
[ -f web ] || exit 8
echo ocr >> calls
[ "$FAIL" != ocr ] || exit 7
""")
    script = (ROOT / "scripts/start.sh").read_text()
    _script(tmp_path / "start", """
set -euo pipefail
. scripts/lib/run-common.sh
ROOT=$PWD LOCK_DIR=lock MODE=serve LAN=0
mkdir "$LOCK_DIR"
APP_LOG=app APP_PID_FILE=pid APP_PROC_NEEDLE=app CHAT_URL=local ANSWER_LOG=answer WORKER_LOG=worker
worker_running=1 answer_running=1 mcp_running=0
check_openai_key() { :; }
start_mcp() {
  for i in {1..50}; do
    if [ -f web ]; then [ "$FAIL" != mcp ]; return; fi
    sleep 0.01
  done
  return 1
}
launch_bg() { echo web >> calls; }
healthz_ok() { :; }
live_matching_pid() { touch web; }
""" + script[script.index('# --- PostgreSQL は必須'):])

    def run(fail="", keep=False, bootstrap=False):
        (tmp_path / "calls").write_text("")
        (tmp_path / "web").unlink(missing_ok=True)
        env = dict(PATH=f"{tmp_path}:{os.environ['PATH']}", PY=sys.executable, FAIL=fail,
                   SHERPA_STORE_WAIT="1" if fail == "hang" else "0",
                   SHERPA_KEEP_RUNNING_STORES=str(int(keep)))
        result = subprocess.run(["bash", "scripts/install/bootstrap.sh" if bootstrap else "start"],
                                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=8)
        return result, (tmp_path / "calls").read_text()

    return run


@pytest.mark.parametrize("failure", ["elasticsearch", "neo4j", "es", "graph", "both"])
def test_search_failure_does_not_stop_web_and_recovers(start, failure):
    result, calls = start(failure)
    assert result.returncode == 0 and "web" in calls and "ocr" in calls
    assert result.stderr.count("起動・応答を確認できません") == (2 if failure == "both" else 1)
    result, calls = start()
    assert result.returncode == 0 and not result.stderr
    assert calls.count("--max-time 3") == 2


@pytest.mark.slow
def test_unresponsive_search_is_bounded(start):
    result, calls = start("hang")
    assert result.returncode == 0 and "web" in calls
    assert result.stderr.count("起動・応答を確認できません") == 2


def test_postgres_and_initial_bootstrap_stay_required(start):
    result, calls = start("pg")
    assert result.returncode != 0 and "web" not in calls
    for fail in ("graph", "es"):
        result, _ = start(fail, bootstrap=True)
        assert result.returncode != 0


def test_restart_web_preserves_running_services(start):
    result, calls = start(keep=True)
    assert result.returncode == 0 and calls.count("up -d") == 1 and "--no-recreate neo4j" in calls and "ocr" not in calls


@pytest.mark.parametrize("failure,code", [("mcp", 1), ("ocr", 7)])
def test_worker_failure_reported_after_web_accepts_requests(start, failure, code):
    result, calls = start(failure)
    assert result.returncode == code and "web" in calls
    assert "【失敗】" in result.stderr


def test_only_web_tolerates_remote_search_connection_failure(tmp_path):
    check = tmp_path / "scripts/checks/check-ports.sh"
    check.parent.mkdir(parents=True)
    shutil.copy(ROOT / "scripts/checks/check-ports.sh", check)
    _script(tmp_path / "scripts/lib/run-common.sh", """
sherpa_env_default() { :; }
sherpa_project() { :; }
sherpa_dotenv_file() { echo .env; }
""")
    for name, code in (("getent", 0), ("timeout", 1), ("ss", 0)):
        _script(tmp_path / name, f"exit {code}")

    def run(*args, **settings):
        env = dict(PATH=f"{tmp_path}:{os.environ['PATH']}", ES_URL="http://search.invalid:9200",
                   NEO4J_URI="bolt://graph.invalid:7687")
        return subprocess.run(["bash", check, *args], env={**env, **settings},
                              capture_output=True, text=True)

    assert run().returncode != 0
    result = run("--web")
    assert result.returncode == 0 and result.stderr.count("WARN") == 2
    assert run("--web", DATABASE_URL="postgresql://pg.invalid:5432").returncode != 0
    assert run("--web", ES_URL="http://localhost:9201").returncode != 0
