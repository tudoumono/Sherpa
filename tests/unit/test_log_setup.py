"""ログの配線、除外、追跡情報と退避後の書き込み。"""
from __future__ import annotations

import io
import logging

import pytest

from sherpa import log_setup


@pytest.fixture(autouse=True)
def _isolated_log_state():
    """各テストの前後でこのモジュールが付けた handler・`_configured` ガードを完全に外す
    （pytest プロセス内でロガーはシングルトンのため、テスト間の handler 蓄積を防ぐ）。"""
    log_setup._reset_state_for_tests()
    yield
    log_setup._reset_state_for_tests()


def _own_handlers(logger_name: str) -> list[logging.Handler]:
    return [h for h in logging.getLogger(logger_name).handlers if getattr(h, log_setup._HANDLER_MARK, False)]


# ---- configure_logging(): pytest 既定ガード ----

def test_configure_logging_is_noop_during_pytest_by_default(tmp_path, monkeypatch):
    """SHERPA_TEST_DB_ISOLATED が立つ pytest 実行中は、force なしの呼び出しで実ファイル/handler を作らない
    （テスト実行のたびに data/run/*.log を散らかさない・実行中サーバのログを誤って退避しないため）。"""
    monkeypatch.setenv("SHERPA_TEST_DB_ISOLATED", "1")
    log_setup.configure_logging(log_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []
    for logger_name, _ in log_setup._SUBSYSTEM_LOGGERS.values():
        assert _own_handlers(logger_name) == []
    assert _own_handlers("sherpa") == []


# ---- configure_logging(force=True): 実際の配線 ----

def test_configure_logging_creates_one_file_per_subsystem(tmp_path):
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    for _name, (_logger_name, filename) in log_setup._SUBSYSTEM_LOGGERS.items():
        assert (tmp_path / filename).exists()


def test_usage_subsystem_is_registered(tmp_path):
    """LOG-UX（2026-09-04）: `sherpa.usage` ロガー（`metering.record()` が使う）が usage.log へ配線される
    （registry に1行足すだけで他の受け入れテスト群が自動的に検証する契約・本テストは名前を明示で固定）。"""
    assert log_setup._SUBSYSTEM_LOGGERS["usage"] == ("sherpa.usage", "usage.log")
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    assert (tmp_path / "usage.log").exists()
    logging.getLogger("sherpa.usage").info("kind=embed provider=openai model=m in=1 cached=0 out=0 calls=1")
    for h in logging.getLogger("sherpa.usage").handlers:
        h.flush()
    assert "kind=embed" in (tmp_path / "usage.log").read_text(encoding="utf-8")


def test_codex_subsystem_is_registered(tmp_path):
    """Codex CLI 実行の開始/終了サマリ（`providers/base.py::_log_codex`）が codex.log 専用へ
    配線される（`sherpa` ロガー本体＝run ログには INFO は伝播しない）。"""
    assert log_setup._SUBSYSTEM_LOGGERS["codex"] == ("sherpa.codex", "codex.log")
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    assert (tmp_path / "codex.log").exists()
    logging.getLogger("sherpa.codex").info("start conv=1 uid=u1 config=openai")
    for h in logging.getLogger("sherpa.codex").handlers:
        h.flush()
    assert "start conv=1" in (tmp_path / "codex.log").read_text(encoding="utf-8")


def test_subsystem_info_and_warning_are_not_repeated_in_run_log_but_error_is(tmp_path, monkeypatch):
    """専用ログへ書いた INFO・WARNING は run ログ（stderr）へ重ねて出さない＝`make logs` に同じ行が二重に並ばない。
    ERROR 以上と、専用ログ以外のロガーの WARNING は run ログへも出る。"""
    fake_stderr = io.StringIO()
    monkeypatch.setattr(log_setup.sys, "stderr", fake_stderr)
    log_setup.configure_logging(force=True, log_dir=tmp_path)

    embed_logger_name, embed_filename = log_setup._SUBSYSTEM_LOGGERS["embed"]
    logger = logging.getLogger(embed_logger_name)
    logger.info("詳細情報")
    logger.warning("障害の疑いあり")
    logger.error("止まりました")
    logging.getLogger("sherpa.ingest.worker").warning("ワーカー本体の警告")
    for h in logger.handlers:
        h.flush()
    for h in logging.getLogger("sherpa").handlers:
        h.flush()

    file_content = (tmp_path / embed_filename).read_text(encoding="utf-8")
    assert "詳細情報" in file_content
    assert "障害の疑いあり" in file_content

    run_output = fake_stderr.getvalue()
    assert "障害の疑いあり" not in run_output
    assert "詳細情報" not in run_output
    assert "止まりました" in run_output
    assert "ワーカー本体の警告" in run_output


def test_operations_and_errors_are_retained_with_request_id(tmp_path, monkeypatch):
    from sherpa.ext import request_id

    stderr = io.StringIO()
    monkeypatch.setattr(log_setup.sys, "stderr", stderr)
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    request_id._attach_request_id_filter()
    token = request_id._request_id_ctx.set("trace-123")
    try:
        logging.getLogger("sherpa.operations").info("worker ready")
        logging.getLogger("sherpa").error("test failure")
    finally:
        request_id._request_id_ctx.reset(token)
    assert "worker ready request_id=trace-123" in stderr.getvalue()
    errors = (tmp_path / "errors.log").read_text()
    assert "test failure request_id=trace-123" in errors and "worker ready" not in errors


def test_subsystem_loggers_are_children_of_sherpa_namespace(tmp_path):
    """"sherpa" 配下の子ロガーであること＝ ERROR 以上が自然に run ログへ伝播する前提（propagate 既定 True）。"""
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    for _name, (logger_name, _filename) in log_setup._SUBSYSTEM_LOGGERS.items():
        assert logger_name == "sherpa" or logger_name.startswith("sherpa.")
        assert logging.getLogger(logger_name).propagate is True


def test_double_registration_guard_does_not_accumulate_handlers(tmp_path):
    """同一プロセスで configure_logging(force=True) を2回呼んでも handler は各1個のまま
    （二重登録ガード）。2回目は新しい log_dir を向く（テスト間の実際の切替を兼ねて検証）。"""
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    log_setup.configure_logging(force=True, log_dir=dir_a)
    log_setup.configure_logging(force=True, log_dir=dir_b)
    for _name, (logger_name, filename) in log_setup._SUBSYSTEM_LOGGERS.items():
        assert len(_own_handlers(logger_name)) == 1
        assert (dir_b / filename).exists()
    assert len(_own_handlers("sherpa")) == 2


def test_process_guard_default_call_configures_only_once(tmp_path, monkeypatch):
    """force なしの呼び出しは `_configured` が立った後は何もしない（プロセスにつき1回だけ効く）。"""
    monkeypatch.delenv("SHERPA_TEST_DB_ISOLATED", raising=False)
    log_setup.configure_logging(log_dir=tmp_path)
    assert list(tmp_path.iterdir()) != []
    dir_b = tmp_path / "b"
    log_setup.configure_logging(log_dir=dir_b)   # 既に _configured=True なので無視される
    assert not dir_b.exists()


# ===== access ログの監視ノイズ除去（実利用フィードバック 2026-09-03） =====

def _access_record(path, status, args_override=None):
    import logging
    r = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                          '%s - "%s %s HTTP/%s" %d', args_override if args_override is not None
                          else ("127.0.0.1:1", "GET", path, "1.1", status), None)
    return r


def test_access_filter_drops_healthz_success():
    from sherpa.log_setup import _AccessLogNoiseFilter
    f = _AccessLogNoiseFilter()
    assert f.filter(_access_record("/healthz", 200)) is False
    assert f.filter(_access_record("/notifications", 200)) is False
    assert f.filter(_access_record("/healthz?x=1", 200)) is False


def test_access_filter_keeps_errors_and_other_paths():
    from sherpa.log_setup import _AccessLogNoiseFilter
    f = _AccessLogNoiseFilter()
    assert f.filter(_access_record("/healthz", 503)) is True     # 監視パスでもエラーは残す
    assert f.filter(_access_record("/chat/turns", 200)) is True
    assert f.filter(_access_record("/worlds/w/refresh", 200)) is True


def test_access_filter_fail_open_on_unexpected_args():
    from sherpa.log_setup import _AccessLogNoiseFilter
    f = _AccessLogNoiseFilter()
    assert f.filter(_access_record("/healthz", 200, args_override=("only",))) is True


def test_configure_attaches_access_filter_once(tmp_path):
    import logging
    from sherpa import log_setup
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    flt = [f for f in logging.getLogger("uvicorn.access").filters
           if isinstance(f, log_setup._AccessLogNoiseFilter)]
    assert len(flt) == 1


def test_configure_logging_adds_timestamps_to_uvicorn_handlers(tmp_path):
    """uvicorn アクセス行に時刻が無い（実利用フィードバック 2026-09-04）: configure_logging が
    uvicorn/uvicorn.access/uvicorn.error の既存ハンドラへ時刻付きフォーマッタを差し替える。"""
    import logging

    from sherpa import log_setup
    lg = logging.getLogger("uvicorn.access")
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))   # uvicorn 既定相当（時刻なし）
    lg.addHandler(h)
    try:
        log_setup.configure_logging(force=True, log_dir=tmp_path)
        assert "asctime" in (h.formatter._fmt or "")
    finally:
        lg.removeHandler(h)
        log_setup._reset_state_for_tests()


def test_run_dir_shell_and_python_agree_on_relative_path(tmp_path):
    import os
    import pathlib
    import subprocess

    root = pathlib.Path(log_setup.__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k != "SHERPA_ENV_FILE"}
    env.update({"RUN_DIR": "data/run-x", "SHERPA_ENV_FILE": str(tmp_path / "none.env"),
                "SHERPA_LOG_DIR": "/elsewhere"})
    sh = subprocess.run(
        ["bash", "-c", f'cd "{tmp_path}"; . "{root}/scripts/lib/run-common.sh"; printf "%s" "$APP_LOG"; sherpa_warn_legacy_log_dir'],
        env=env, capture_output=True, text=True, timeout=60)
    py = subprocess.run(["python3", "-c", "from sherpa import log_setup; print(log_setup.run_dir())"],
                        cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert sh.stdout == str(root / "data" / "run-x" / "api.log")
    assert py.stdout.strip() == str(root / "data" / "run-x")
    assert "SHERPA_LOG_DIR はもう使いません" in sh.stderr


# ---- Web の再起動で取り込みのログを動かさない（Web とワーカーは別プロセス） ----

def _fresh_logging(tmp_path, owner, rotate=True):
    import logging
    from sherpa import log_setup
    for name, _f in log_setup._SUBSYSTEM_LOGGERS.values():
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            lg.removeHandler(h)
    log_setup.configure_logging(log_dir=tmp_path, force=True, rotate=rotate, owner=owner)


def test_web_start_rotates_none_of_the_workers_logs_and_worker_keeps_writing_to_the_current_convert_log(tmp_path):
    import logging
    (tmp_path / "convert.log").write_text("MD化を開始します: a.xlsx\n", encoding="utf-8")
    (tmp_path / "codex.log").write_text("old codex\n", encoding="utf-8")
    _fresh_logging(tmp_path, "ingest", rotate=False)          # ワーカーが convert.log に書き始める
    logging.getLogger("sherpa.ingest.convert").info("MD化を開始します: b.xlsx")
    _fresh_logging(tmp_path, "web")                            # Web の再起動（起動処理のログ退避）
    names = sorted(p.name for p in tmp_path.glob("*.log"))
    assert "convert.log" in names and not [n for n in names if n.startswith("convert-")]   # 取り込みのログは動かない
    assert not [n for n in names if n.startswith("codex-")]    # codex.log の持ち主は回答のワーカー
    _fresh_logging(tmp_path, "answer")                         # 回答のワーカーの起動
    assert (tmp_path / "codex.log").read_text() == "old codex\n"
    logging.getLogger("sherpa.ingest.convert").info("MD化が完了しました: b.xlsx")
    text = (tmp_path / "convert.log").read_text(encoding="utf-8")
    assert "a.xlsx" in text and "b.xlsx" in text


def test_handler_reopens_when_another_process_renames_the_file(tmp_path):
    import logging
    _fresh_logging(tmp_path, "ingest", rotate=False)
    lg = logging.getLogger("sherpa.ingest.convert")
    lg.info("before")
    (tmp_path / "convert.log").rename(tmp_path / "convert-20260101-000000.log")   # 別プロセスが退避した
    lg.info("after")
    assert "after" in (tmp_path / "convert.log").read_text(encoding="utf-8")
    assert "after" not in (tmp_path / "convert-20260101-000000.log").read_text(encoding="utf-8")


def test_polled_screen_requests_are_dropped_on_success_but_errors_and_other_apis_stay():
    from sherpa.log_setup import _AccessLogNoiseFilter
    f = _AccessLogNoiseFilter()
    for path in ("/worlds/w1/status", "/worlds/ab-12_c/status?x=1", "/ingest/workers",
                 "/chat/turns/running", "/health/summary", "/admin/ops/background"):
        assert f.filter(_access_record(path, 200)) is False, path
        assert f.filter(_access_record(path, 304)) is False, path
        assert f.filter(_access_record(path, 500)) is True, path
        assert f.filter(_access_record(path, 404)) is True, path
    for path in ("/worlds/w1/refresh", "/worlds/w1/status/extra", "/worlds/status", "/ingest/runs",
                 "/ingest/workers/x", "/worlds", "/admin/ops/background/123/cancel"):
        assert f.filter(_access_record(path, 200)) is True, path


def test_the_tool_server_sets_up_its_logging_before_it_serves(monkeypatch):
    from sherpa.mcp_http import __main__ as mcp_main
    order = []
    monkeypatch.setattr(log_setup, "configure_logging", lambda **kw: order.append(("logging", kw.get("owner"))))
    monkeypatch.setattr(mcp_main.uvicorn, "run", lambda *a, **kw: order.append(("serve", kw.get("access_log", True))))
    monkeypatch.setattr(mcp_main, "create_app", lambda port: object())
    mcp_main.main()
    assert order == [("logging", "mcp"), ("serve", True)]


def test_log_operation_ids_survive_failure_without_spilling_into_next_call(tmp_path):
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    logger = logging.getLogger("sherpa.usage")
    with pytest.raises(RuntimeError):
        with log_setup.operation("回答処理", turn_id="abc", conv=10):
            logger.info("kind=chat")
            raise RuntimeError
    with log_setup.operation("取り込み処理", run_id=7):
        logger.info("kind=embed")
    first, second = (tmp_path / "usage.log").read_text().splitlines()
    assert "turn_id=abc conv=10" in first
    assert "turn_id" not in second and "run_id=7" in second


def test_reports_and_masked_diagnostics_follow_real_rotated_logs(tmp_path):
    from scripts.checks import collect_diagnostics
    from scripts.reports import log_report

    from sherpa import log_files, log_maintenance, metering

    log_setup.configure_logging(log_dir=tmp_path, force=True)
    convert = logging.getLogger("sherpa.ingest.convert")
    for i in range(3):
        with log_setup.operation("取り込み処理", run_id=42):
            convert.info("MD化を開始します: 非公開/%s.docx（RSS 1.2G）", i)
        with log_setup.operation("回答処理", turn_id="abc", conv=11):
            metering.log_usage_line("chat", "ollama", "sample", {"input_tokens": 7}, 1, None, 1.5)
        if i < 2:
            for name in ("convert.log", "usage.log"):
                log_files.split(tmp_path / name, 0, force=True)
            log_maintenance.maintain(tmp_path, {})
    assert len(list(tmp_path.glob("convert-*.log.gz"))) == 2
    report = log_report.render_report(tmp_path, ["convert", "usage"], True)
    assert "件数: 2" in report and "非公開/0.docx" in report and "run_id=" not in report
    assert "kind=chat: in=21" in report and "calls=3" in report
    bundle = collect_diagnostics.build_logs_bundle(tmp_path, 1, 2)
    logs = b"".join(data for _, data in bundle).decode()
    assert "非公開" not in logs and "RSS 1.2G" in logs
    masked = collect_diagnostics.build_log_report_text(bundle)
    assert "件数: 2" in masked and "kind=chat: in=21" in masked
