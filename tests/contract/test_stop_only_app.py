"""make restart-web（scripts/stop.sh の STOP_ONLY=app）はアプリ（Web）だけを止め、回答のワーカー・道具のサーバー・取り込みワーカーは止めない。
全部を止めるとき（STOP_ONLY=all）は回答のワーカーも止める。外部の境界（docker・各プロセス）だけを差し替える。
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from _fake_bin import write_fake

ROOT = Path(__file__).resolve().parents[2]


def _app(tmp_path: Path) -> tuple[Path, dict]:
    root = tmp_path / "app"
    for rel in ("scripts/stop.sh", "scripts/lib/run-common.sh", "scripts/lib/install_state.sh"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, root / rel)
    (root / ".env").write_text("", encoding="utf-8")
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    write_fake(bindir / "docker", "#!/bin/sh\nexit 0\n")
    run = tmp_path / "run"
    run.mkdir()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "SHERPA_ENV_FILE": str(root / ".env"),
           "RUN_DIR": str(run), "KEEP_STORES": "1"}
    for kind in ("APP", "WORKER", "MCP", "ANSWER"):
        env[f"{kind}_PID_FILE"] = str(run / f"{kind.lower()}.pid")
        env[f"{kind}_PROC_NEEDLE"] = "sleep"
    return root, env


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _spawn(tmp_path: Path, names: tuple[str, ...]) -> dict:
    """名前ごとに sleep を起こし、pid ファイルに書く（親の居ないプロセスにして、止まったらすぐ片付くようにする）。"""
    pids = {}
    for name in names:
        out = subprocess.run(["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True, check=True)
        pid = int(out.stdout.strip())
        (tmp_path / "run" / f"{name}.pid").write_text(str(pid), encoding="utf-8")
        pids[name] = pid
    return pids


@pytest.mark.parametrize("only, stopped", [("app", {"app"}), ("all", {"app", "answer", "mcp", "worker"})])
def test_stop_only_app_keeps_answer_worker_and_tool_server(tmp_path, only, stopped):
    root, env = _app(tmp_path)
    pids = _spawn(tmp_path, ("app", "answer", "mcp", "worker"))
    try:
        r = subprocess.run(["bash", "scripts/stop.sh"], cwd=root, env={**env, "STOP_ONLY": only},
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        assert {n for n, pid in pids.items() if not _alive(pid)} == stopped, r.stdout
        if only == "all":   # 区切りを待つ間も画面を使えるように、取り込みワーカーを先に止める
            assert r.stdout.index("取り込みワーカー を停止") < r.stdout.index("Slouch アプリ を停止")
    finally:
        for pid in pids.values():
            if _alive(pid):
                os.kill(pid, 9)


def _unit(name: str) -> dict:
    """systemd の unit の `[Service]`・`[Unit]` の鍵 → 値（同じ鍵が複数あれば並べる）。"""
    out: dict = {}
    for line in (ROOT / "deploy" / "systemd" / name).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out.setdefault(k.strip(), []).append(v.strip())
    return out


def test_answer_worker_unit_runs_the_same_way_as_the_other_units():
    """回答のワーカーの unit は、ほかの unit と同じ利用者・環境・書き込み先で台本を起こし、止まり方の待ち（10 秒＋後始末）より長く待つ。"""
    answer, api, mcp = _unit("sherpa-answer.service"), _unit("sherpa-api.service"), _unit("sherpa-mcp.service")
    assert answer["ExecStart"] == ["/opt/sherpa/Sherpa/scripts/run-answer-worker.sh serve"]
    for key in ("User", "Group", "WorkingDirectory", "Environment", "UMask", "RestartPreventExitStatus", "KillMode",
                "NoNewPrivileges", "PrivateTmp", "ProtectHome", "ProtectSystem", "ReadOnlyPaths", "ReadWritePaths", "WantedBy"):
        assert answer[key] == api[key], key
    assert answer["Restart"] == ["on-failure"]
    assert int(answer["TimeoutStopSec"][0]) > 30
    assert "sherpa-mcp.service" in answer["After"][0] and answer["Wants"] == mcp["Wants"]


@pytest.mark.slow
def test_stop_only_app_keeps_answer_and_tool_server_units_running(tmp_path):
    """systemd で動いているとき、STOP_ONLY=app はアプリの unit だけを止め、全部を止めるときは回答のワーカーの unit も止める。"""
    root, env = _app(tmp_path)
    log = tmp_path / "systemctl.log"
    bindir = tmp_path / "fakebin"
    write_fake(bindir / "systemctl",
        '#!/bin/sh\ncase "$1" in\n'
        '  list-units) printf "%s\\n" "sherpa-api.service loaded active running a" "sherpa-mcp.service loaded active running m" '
        '"sherpa-answer.service loaded active running w" "sherpa-ingest.service loaded active running i" ;;\n'
        '  show) echo "$FAKE_WD" ;;\n'
        f'  stop) echo "stop $2" >> {log} ;;\n'
        'esac\n')
    env = {**env, "FAKE_WD": str(root), "SHERPA_SYSTEMD_RUN_DIR": str(tmp_path)}
    r = subprocess.run(["bash", "scripts/stop.sh"], cwd=root, env={**env, "STOP_ONLY": "app"},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert log.read_text(encoding="utf-8").split("\n")[:-1] == ["stop sherpa-api.service"]
    log.unlink()
    r = subprocess.run(["bash", "scripts/stop.sh"], cwd=root, env={**env, "STOP_ONLY": "all"},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    stops = log.read_text(encoding="utf-8").split("\n")[:-1]
    assert stops[0] == "stop sherpa-ingest.service"
    assert sorted(stops[1:]) == ["stop sherpa-answer.service", "stop sherpa-api.service", "stop sherpa-mcp.service"]


@pytest.mark.slow
@pytest.mark.parametrize("cancel", [True, False])
def test_restart_drains_before_stop_or_preserves_app_on_cancel(tmp_path, cancel):
    import signal
    import sys
    import time
    from sherpa import store, update_wait

    store.init_schema()
    root, env = _app(tmp_path)
    shutil.copy2(ROOT / "Makefile", root)
    (root / "sherpa").symlink_to(ROOT / "sherpa", target_is_directory=True)
    started = root / "started"
    script = root / "scripts/start.sh"
    script.write_text("#!/bin/sh\ntouch started\n")
    script.chmod(0o700)
    env.update(SHERPA_VENV=sys.prefix, SHERPA_PG_DSN=store._dsn(), FORCE="0")
    pid = _spawn(tmp_path, ("app",))["app"]
    version = uuid4().hex
    _, queued = store.enqueue_ingest_run("sample-" + version, "refresh", {}, "fresh", version)   # 順番待ちは待たない
    process = None
    log = tmp_path / "restart.log"
    try:
        with update_wait.synchronous_work(), log.open("w") as output_file:
            process = subprocess.Popen(["make", "restart"], cwd=root, env=env, start_new_session=True,
                                       stdout=output_file, stderr=subprocess.STDOUT, text=True)
            deadline = time.monotonic() + 10
            while "外部API 1件" not in log.read_text():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(.1)
            assert update_wait.status(False)["waiting"]
            assert "再起動後に続ける取り込み 1件（順番待ち 1件）" in log.read_text()
            assert _alive(pid) and not started.exists()
            if cancel:
                os.killpg(process.pid, signal.SIGINT)
                process.communicate(timeout=10)
        process.wait(timeout=20)
        assert not update_wait.status(False)["waiting"]
        assert _alive(pid) == cancel and started.exists() != cancel
        assert (process.returncode == 0) != cancel
        if not cancel:
            assert "待機完了" in log.read_text()
            assert store.count_queued_runs(version)[0] == 1
    finally:
        with store._connect(autocommit=True) as c:
            c.execute("DELETE FROM ingest_runs WHERE id=%s", (queued["id"],))
        if process and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=10)
        if _alive(pid):
            os.kill(pid, 9)
