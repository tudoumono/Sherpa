"""サーバー状態と取り込み状態を別々に読める運用コマンドの出力契約。"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.contract.test_start_mcp_window import listener

ROOT = Path(__file__).resolve().parents[2]


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


def _fake_status_commands(tmp_path: Path) -> tuple[Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  *\"compose version\"*) exit 0 ;;\n"
        "  *\"info --format\"*) echo 17179869184; exit 0 ;;\n"
        "esac\n"
        "if [ \"$1\" = info ]; then exit 0; fi\n"
        "if [ \"$1\" = compose ]; then\n"
        "  eval 'last=${'$'#}'\n"
        "  case \" $* \" in *\" ps -q \"*) echo \"${last}-cid\" ;; esac\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"$1\" = inspect ]; then\n"
        "  case \"$*\" in *Health*) echo healthy ;; *) echo running ;; esac\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    python = venv / "python"
    python.write_text("#!/bin/sh\necho NONE\n", encoding="utf-8")
    python.chmod(0o755)
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    return bindir, env_file


def test_status_shows_overall_server_rows_and_final_guidance(tmp_path):
    import socket
    bindir, env_file = _fake_status_commands(tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free = sock.getsockname()[1]
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "RUN_DIR": str(tmp_path / "run"),
        "SHERPA_ENV_FILE": str(env_file),
        "SHERPA_LAN": "0",
        "SHERPA_VENV": str(tmp_path / "venv"),
        "SHERPA_MCP_HTTP_PORT": str(free),
    }
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/status.sh")], check=False, env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == "止まっているもの: アプリ・取り込みワーカー・回答のワーカー・道具のサーバー・OCRワーカー"
    assert "[未使用]" in next(line for line in lines if "Caddy" in line)
    assert "使っていない" in next(line for line in lines if "Caddy" in line)
    assert "取り込み中:" not in result.stdout
    assert lines.index("=== 案内 ===") > lines.index("=== メモリの割り振り ===")
    assert "全部を起動: make start" in lines[-2]

    descriptions = {
        "PostgreSQL": "動いています",
        "Elasticsearch": "動いています",
        "Neo4j": "動いています",
        "アプリ": "未起動",
        "取り込みワーカー": "未起動",
        "回答のワーカー": "未起動",
        "道具のサーバー": "未起動",
        "Caddy": "使っていない",
        "OCRワーカー": "未起動",
    }
    starts = set()
    for name, description in descriptions.items():
        line = next(row for row in lines if name in row and description in row)
        starts.add(_display_width(line[:line.index(description)]))
    assert starts == {33}


@pytest.mark.slow
def test_status_does_not_show_the_answer_worker_ok_when_it_does_not_accept(tmp_path):
    """回答のワーカーのプロセスはいても、受付と同じ判定（同じ版の心拍）が通らなければ [OK] にしない。"""
    import socket
    import sys
    bindir, env_file = _fake_status_commands(tmp_path)
    (tmp_path / "venv" / "bin" / "python").write_text(
        "#!/bin/sh\nif grep -q _ping_answer_worker; then echo NG; else echo NONE; fi\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free = sock.getsockname()[1]
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "RUN_DIR": str(run_dir),
           "SHERPA_ENV_FILE": str(env_file), "SHERPA_LAN": "0", "SHERPA_VENV": str(tmp_path / "venv"),
           "SHERPA_MCP_HTTP_PORT": str(free)}
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "sherpa.answer_worker"])
    try:
        (run_dir / "answer-worker.pid").write_text(str(worker.pid), encoding="utf-8")
        run = subprocess.run(["bash", str(ROOT / "scripts/status.sh")], check=False, env=env,
                             capture_output=True, text=True, timeout=30)
    finally:
        worker.kill()
        worker.wait()
    assert run.returncode == 0, run.stderr
    row = next(ln for ln in run.stdout.splitlines() if " 回答のワーカー " in ln)
    assert "[OK]" not in row and "[注意]" in row and "受け付けていません" in row, row


_DB_ENV = {"SHERPA_PG_DSN": "host=db.example port=6543 dbname=d user=u password=pw-dsn",
           "DATABASE_URL": "postgresql://u:pw-url@db.example:6543/d", "PGHOST": "db.example", "PGPORT": "6543",
           "PGDATABASE": "d", "PGUSER": "u", "PGPASSWORD": "pw-pg", "POSTGRES_PASSWORD": "pw-postgres"}


@pytest.mark.slow
def test_status_probes_the_workers_with_the_db_settings_from_the_env_file(tmp_path):
    """.env で DB の接続先を変えていても、回答のワーカーと OCR ワーカーの確かめはその接続先で行う。"""
    import socket
    import sys
    bindir, env_file = _fake_status_commands(tmp_path)
    env_file.write_text("".join(f"{k}='{v}'\n" for k, v in _DB_ENV.items()), encoding="utf-8")
    has_db = " && ".join(f'[ "${k}" = \'{v}\' ]' for k, v in _DB_ENV.items())
    (tmp_path / "venv" / "bin" / "python").write_text(
        "#!/bin/sh\nsrc=$(cat)\n"
        f"if ! {{ {has_db}; }}; then echo ERROR; exit 0; fi\n"
        'case "$src" in *_ping_answer_worker*) echo NG ;; *worker_availability_summary*) echo "WARN|確認が必要 1台" ;;'
        " *) echo NONE ;; esac\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free = sock.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k not in _DB_ENV}
    env.update({"PATH": f"{bindir}:{os.environ['PATH']}", "RUN_DIR": str(run_dir), "SHERPA_ENV_FILE": str(env_file),
                "SHERPA_LAN": "0", "SHERPA_VENV": str(tmp_path / "venv"), "SHERPA_MCP_HTTP_PORT": str(free)})
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "sherpa.answer_worker"])
    try:
        (run_dir / "answer-worker.pid").write_text(str(worker.pid), encoding="utf-8")
        run = subprocess.run(["bash", str(ROOT / "scripts/status.sh")], check=False, env=env,
                             capture_output=True, text=True, timeout=30)
    finally:
        worker.kill()
        worker.wait()
    assert run.returncode == 0, run.stderr
    lines = run.stdout.splitlines()
    answer = next(ln for ln in lines if " 回答のワーカー " in ln)
    assert "[OK]" not in answer and "受け付けていません" in answer, answer
    ocr = next(ln for ln in lines if " OCRワーカー " in ln)
    assert "[注意]" in ocr and "確認が必要 1台" in ocr, ocr
    assert not any(v in run.stdout + run.stderr for k, v in _DB_ENV.items() if "PASSWORD" in k)


@pytest.mark.slow
def test_status_counts_the_tool_server_as_stopped_when_it_does_not_answer(tmp_path):
    """道具のサーバー（HTTP の窓口）が動いていなければ、止まっているものに数えて起こし方を案内する。"""
    import socket
    bindir, env_file = _fake_status_commands(tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free = sock.getsockname()[1]
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "RUN_DIR": str(tmp_path / "run"),
           "SHERPA_ENV_FILE": str(env_file), "SHERPA_LAN": "0", "SHERPA_VENV": str(tmp_path / "venv"),
           "SHERPA_MCP_HTTP_PORT": str(free)}
    run = subprocess.run(["bash", str(ROOT / "scripts/status.sh")], check=False, env=env,
                         capture_output=True, text=True, timeout=30)
    lines = run.stdout.splitlines()
    assert lines[0] == "止まっているもの: アプリ・取り込みワーカー・回答のワーカー・道具のサーバー・OCRワーカー"
    assert "未起動" in next(line for line in lines if "道具のサーバー" in line and "[停止]" in line)


def test_status_shows_the_cpu_split_under_the_memory_table(tmp_path):
    bindir, env_file = _fake_status_commands(tmp_path)
    docker = bindir / "docker"
    docker.write_text(docker.read_text(encoding="utf-8").replace("echo 17179869184", "echo 17179869184 4"), encoding="utf-8")
    nproc = bindir / "nproc"
    nproc.write_text("#!/bin/sh\necho 4\n", encoding="utf-8")
    nproc.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "RUN_DIR": str(tmp_path / "run"),
        "SHERPA_ENV_FILE": str(env_file),
        "SHERPA_LAN": "0",
        "SHERPA_VENV": str(tmp_path / "venv"),
    }
    env.pop("SHERPA_OCR_CPUS", None)
    env.pop("SHERPA_OCR_THREADS", None)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/status.sh")], check=False, env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    memory, cpu, guide = (lines.index(h) for h in ("=== メモリの割り振り ===", "=== CPUの割り振り ===", "=== 案内 ==="))
    assert memory < cpu < guide
    rows = {row.split()[0]: row.split()[-2] for row in lines[cpu + 1:guide] if row.strip().endswith(("個", "本"))}
    assert rows == {"全体（機械とDockerの小さい方）": "4", "OCRワーカー1本の上限": "2", "OCRワーカーの本数": "1", "他に残す": "2"}
    assert any(row.split()[0] == "OCRワーカー1本のスレッド" and row.split()[-1] == "2" for row in lines[cpu + 1:guide])


def _ingest_status_module():
    spec = importlib.util.spec_from_file_location("ingest_status", ROOT / "scripts/ingest_status.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _completed_at_from(runs):
    """正常終了の run の反映時刻を、store の照会と同じ条件で返す。"""
    return next((r["published_at"] for r in runs
                 if r.get("status") in ("auto_published", "auto_published_with_flags")
                 and r.get("published_at") is not None), None)


def _brief(run):
    """run の行を、store の `get_last_finished_run_brief` が返す形にする。"""
    return {"status": run["status"], "created_at": run["created_at"], "snapshot": run.get("extraction_snapshot")}


def _patch_reads(module, monkeypatch, *, worlds, latest=None, finished=None, completed_at=None, ocr=None):
    monkeypatch.setattr(module.store, "list_worlds_db", lambda **_k: worlds)
    monkeypatch.setattr(module.ingest_store, "get_latest_run_progress", lambda *_a, **_k: latest)
    monkeypatch.setattr(module.ingest_store, "get_last_finished_run_brief", lambda *_a, **_k: finished)
    monkeypatch.setattr(module.ingest_store, "get_latest_completed_run_at", lambda *_a, **_k: completed_at)
    monkeypatch.setattr(module.ocr_documents, "progress_counts", lambda *_a, **_k: ocr or _ocr_counts())


def _ocr_counts(**values):
    counts = dict.fromkeys((
        "reading_jobs", "reading_documents", "processed", "failed", "awaiting_publication",
    ), 0)
    return {**counts, **values, "updated_at": None}


def test_ingest_status_prints_one_folder_from_read_boundaries(monkeypatch, capsys):
    module = _ingest_status_module()
    now = datetime.now(UTC)
    _patch_reads(
        module, monkeypatch,
        worlds=[{"world_id": "sample", "label": "共有資料", "last_sig": "a" * 64}],
        latest={"status": "extracting", "created_at": now - timedelta(seconds=65),
                "progress": {"stage_label": "全文検索へ反映中"}},
        finished=_brief({"status": "failed", "created_at": now - timedelta(days=1),
                         "extraction_snapshot": {"flags": [{"reason": "es_index_failed:bulk_failed"}]}}),
        completed_at=now - timedelta(days=2),
        ocr=_ocr_counts(reading_jobs=2, reading_documents=1, processed=3, failed=1, awaiting_publication=4),
    )

    assert module.main() == 0
    output = capsys.readouterr().out
    assert "資料フォルダ: 共有資料（sample）" in output
    assert "今の取り込み: 取り込み中／段: 全文検索へ反映中／経過:" in output
    assert "前回の失敗:" in output and "全文検索への反映に失敗したため" in output
    assert f"最後まで終わった取り込み: {module._time_text(now - timedelta(days=2))}" in output
    assert "画像内文字の読み取り: 残り 2件（1資料）／読み取り済み 3件／失敗 1件" in output
    assert "画像内文字の grep 用の平文: 公開待ち 4資料" in output


def _print_status_for_runs(module, monkeypatch, capsys, runs, *, last_sig="a" * 64, completed_at=None):
    finished = next((run for run in runs if run.get("status") not in ("queued", "extracting")), None)
    _patch_reads(
        module, monkeypatch,
        worlds=[{"world_id": "sample", "label": "sample", "last_sig": last_sig}],
        latest=runs[0] if runs else None,
        finished=_brief(finished) if finished else None,
        completed_at=completed_at if completed_at is not None else _completed_at_from(runs),
    )
    assert module.main() == 0
    return capsys.readouterr().out


def test_ingest_status_failed_run_with_published_at_is_not_completed(monkeypatch, capsys):
    module = _ingest_status_module()
    now = datetime.now(UTC)
    runs = [
        {"status": "failed", "created_at": now - timedelta(hours=1), "published_at": now - timedelta(hours=1),
         "extraction_snapshot": {"flags": [{"reason": "es_index_failed:bulk_failed"}]}},
        {"status": "auto_published_with_flags", "created_at": now - timedelta(days=5),
         "published_at": now - timedelta(days=4)},
    ]
    output = _print_status_for_runs(module, monkeypatch, capsys, runs)
    assert f"最後まで終わった取り込み: {module._time_text(now - timedelta(days=4))}" in output
    assert "前回の失敗: " in output and "前回の失敗: なし" not in output

    output = _print_status_for_runs(module, monkeypatch, capsys, runs[:1])
    assert "最後まで終わった取り込み: 記録なし" in output


def test_ingest_status_finds_completion_older_than_recent_unchanged_runs(monkeypatch, capsys):
    module = _ingest_status_module()
    now = datetime.now(UTC)
    unchanged = [{"status": "auto_published", "created_at": now - timedelta(minutes=i), "published_at": None}
                 for i in range(50)]
    older = now - timedelta(days=7)
    output = _print_status_for_runs(module, monkeypatch, capsys, unchanged, completed_at=older)
    assert f"最後まで終わった取り込み: {module._time_text(older)}" in output


def test_ingest_status_hides_failure_older_than_latest_success(monkeypatch, capsys):
    module = _ingest_status_module()
    now = datetime.now(UTC)
    runs = [
        {"status": "auto_published", "created_at": now - timedelta(hours=1),
         "published_at": now - timedelta(hours=1)},
        {"status": "failed", "created_at": now - timedelta(days=1), "published_at": None,
         "extraction_snapshot": {"interrupted": True}},
    ]
    assert "前回の失敗: なし" in _print_status_for_runs(module, monkeypatch, capsys, runs)

    queued_after_failure = [{"status": "queued", "created_at": now, "published_at": None}, runs[1]]
    assert "前回の失敗: " in _print_status_for_runs(module, monkeypatch, capsys, queued_after_failure)
    assert "前回の失敗: なし" not in _print_status_for_runs(module, monkeypatch, capsys, queued_after_failure)


def test_ingest_status_queries_ocr_progress_by_folder(monkeypatch, capsys):
    module = _ingest_status_module()
    signature = "world-signature-not-a-generation-id"
    seen = []
    _patch_reads(module, monkeypatch, worlds=[{"world_id": "sample", "label": "sample", "last_sig": signature}])
    monkeypatch.setattr(module.ocr_documents, "progress_counts",
                        lambda *a, **_k: seen.append(a) or _ocr_counts(reading_jobs=1, awaiting_publication=2))
    assert module.main() == 0
    output = capsys.readouterr().out
    assert seen == [("sample",)]
    assert "残り 1件（0資料）／" in output and "公開待ち 2資料" in output


def test_ingest_status_handles_no_folders_and_database_failure(monkeypatch, capsys):
    module = _ingest_status_module()
    monkeypatch.setattr(module.store, "list_worlds_db", lambda **_k: [])
    assert module.main() == 0
    assert capsys.readouterr().out == "取り込みの状態\n資料フォルダはありません。\n"

    def unavailable(**_k):
        raise OSError("unreachable")

    monkeypatch.setattr(module.store, "list_worlds_db", unavailable)
    assert module.main() == 0
    assert capsys.readouterr().out == "データベースに届きません\n"

    def timed_out(**_k):
        raise module.pg_errors.QueryCanceled("canceled")

    monkeypatch.setattr(module.store, "list_worlds_db", timed_out)
    assert module.main() == 0
    assert capsys.readouterr().out == "データベースに届きません\n"


def test_ingest_status_classified_reasons_match_failure_reasons():
    module = _ingest_status_module()
    for raw in module._CLASSIFIED_REASONS:
        known = module.failure_reasons.describe(raw)["code"] != "other"
        assert known or raw in ("world_not_found", "world_dir_unreachable"), raw
        assert module._reason_text({"flags": [{"reason": raw}]}) != "詳しい理由はログを確認してください", raw
    for prefix in module._CLASSIFIED_PREFIXES:
        assert module._reason_text({"flags": [{"reason": prefix + ":x"}]}) != "詳しい理由はログを確認してください"


def test_ingest_status_read_timeout_follows_environment(monkeypatch):
    module = _ingest_status_module()
    monkeypatch.delenv("SHERPA_INGEST_STATUS_TIMEOUT_SEC", raising=False)
    assert module._read_timeout_ms() == 10000
    monkeypatch.setenv("SHERPA_INGEST_STATUS_TIMEOUT_SEC", "2.5")
    assert module._read_timeout_ms() == 2500
    for broken in ("abc", "0", "-3"):
        monkeypatch.setenv("SHERPA_INGEST_STATUS_TIMEOUT_SEC", broken)
        assert module._read_timeout_ms() == 10000


def test_makefile_exposes_both_status_commands():
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    status = (ROOT / "scripts/status.sh").read_text(encoding="utf-8")
    assert "status:" in makefile and "./scripts/status.sh" in makefile
    assert "ingest-status:" in makefile and "./scripts/ingest_status.sh" in makefile
    assert '取り込み中: ${active_world}（詳しくは make ingest-status）' in status
    assert "処理中" not in status


def test_status_reads_the_ocr_profile_settings_before_probing_the_worker():
    text = (Path(__file__).resolve().parents[2] / "scripts" / "status.sh").read_text(encoding="utf-8")
    load = text.index("sherpa_env_default SHERPA_LAN SHERPA_OCR_MODEL SHERPA_OCR_ONEDNN")
    line = text[load:text.index("\n", load)]
    assert load < text.index("ocr_probe=")
    from sherpa.ingest import ocr_worker
    # 読み取りの設定（engine profile）に入る env は、全部 status でも読む
    for name in ("SHERPA_OCR_MODEL", "SHERPA_OCR_ONEDNN", "SHERPA_OCR_MAX_IMAGE_SIDE", "SHERPA_OCR_MAX_IMAGE_PIXELS"):
        assert name in line, name
    assert ocr_worker


_SYSTEMD_UNITS = (("sherpa-mcp.service", 4101), ("sherpa-answer.service", 4102),
                  ("sherpa-api.service", 4103), ("sherpa-ingest.service", 4104))


def _fake_systemctl(bindir: Path, sd: Path, state: str) -> None:
    """読み込まれた 4 つのユニット（このフォルダを WorkingDirectory にする）を `state` で返す偽の systemctl。"""
    sd.mkdir()
    (sd / "units").write_text("".join(f"{u} loaded {state} running x\n" for u, _ in _SYSTEMD_UNITS), encoding="utf-8")
    for unit, pid in _SYSTEMD_UNITS:
        (sd / unit).write_text(f"WorkingDirectory={ROOT}\nActiveState={state}\n"
                               f"MainPID={pid if state == 'active' else 0}\n", encoding="utf-8")
    systemctl = bindir / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        f"sd='{sd}'\n"
        "case \"$1\" in\n"
        "  list-units) cat \"$sd/units\"; exit 0 ;;\n"
        "  show) ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
        "eval unit=\\${$#}\n"
        "props=''; value=0; prev=''\n"
        "for a in \"$@\"; do [ \"$prev\" = -p ] && props=\"$props $a\"; [ \"$a\" = --value ] && value=1; prev=$a; done\n"
        "for p in $props; do\n"
        "  line=$(grep \"^$p=\" \"$sd/$unit\")\n"
        "  if [ $value = 1 ]; then echo \"${line#*=}\"; else echo \"$line\"; fi\n"
        "done\n",
        encoding="utf-8")
    systemctl.chmod(0o755)


def _run_status_with_systemd(tmp_path: Path, listener, state: str | None):
    bindir, env_file = _fake_status_commands(tmp_path)
    port = listener(window=True)
    run_dir = tmp_path / "systemd-run"
    run_dir.mkdir()
    if state is not None:
        _fake_systemctl(bindir, tmp_path / "sd", state)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "RUN_DIR": str(tmp_path / "run"),
           "SHERPA_ENV_FILE": str(env_file), "SHERPA_LAN": "0", "SHERPA_VENV": str(tmp_path / "venv"),
           "SHERPA_PORT": str(port), "SHERPA_MCP_HTTP_PORT": str(port), "SHERPA_SYSTEMD_RUN_DIR": str(run_dir)}
    return subprocess.run(["bash", str(ROOT / "scripts/status.sh")], check=False, env=env,
                          capture_output=True, text=True, timeout=30)


@pytest.mark.slow
def test_status_shows_active_systemd_units_as_running(tmp_path, listener):
    r = _run_status_with_systemd(tmp_path, listener, "active")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "止まっているもの: OCRワーカー"
    want = {"アプリ": "動いています（systemd の sherpa-api.service・プロセス番号 4103・応答あり）",
            "取り込みワーカー": "動いています（systemd の sherpa-ingest.service・プロセス番号 4104）",
            "回答のワーカー": "動いています（systemd の sherpa-answer.service・プロセス番号 4102）",
            "道具のサーバー": "動いています（systemd の sherpa-mcp.service・プロセス番号 4101・応答あり）"}
    for name, desc in want.items():
        assert any("[OK]" in ln and f" {name} " in ln and ln.endswith(desc) for ln in lines), (name, r.stdout)
    assert "make start" not in r.stdout and "systemctl start" not in r.stdout


@pytest.mark.slow
def test_status_guides_systemctl_start_for_stopped_systemd_units(tmp_path, listener):
    r = _run_status_with_systemd(tmp_path, listener, "inactive")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "止まっているもの: アプリ・取り込みワーカー・回答のワーカー・OCRワーカー"
    assert any("[停止]" in ln and "止まっています（systemd の sherpa-answer.service・状態 inactive・" in ln for ln in lines)
    assert any("[停止]" in ln and ln.endswith("止まっています（systemd の sherpa-api.service・状態 inactive）") for ln in lines)
    assert ("  止まっているものを起動: sudo systemctl start sherpa-answer.service sherpa-api.service sherpa-ingest.service"
            in lines)
    assert "make start" not in r.stdout and "make restart-worker" not in r.stdout


@pytest.mark.slow
def test_status_without_systemctl_keeps_the_pid_file_view(tmp_path, listener):
    if any((Path(d) / "systemctl").exists() for d in os.environ["PATH"].split(os.pathsep)):
        pytest.skip("systemctl がある機械")
    r = _run_status_with_systemd(tmp_path, listener, None)
    assert r.returncode == 0 and r.stderr == ""
    lines = r.stdout.splitlines()
    assert lines[0] == "止まっているもの: アプリ・取り込みワーカー・回答のワーカー・OCRワーカー"
    assert any("[停止]" in ln and ln.endswith(" 未起動") and " アプリ " in ln for ln in lines)
    assert "systemd" not in r.stdout.replace("このコマンドの管理外・systemd など", "")
    assert "  全部を起動: make start" in lines
