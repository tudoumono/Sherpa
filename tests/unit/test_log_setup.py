"""sherpa/log_setup.py（LOG-2・サブシステム別ログ分離・2026-09-03）の受け入れテスト。

対象: `configure_logging()` が LibreOffice 変換／MD 変換（取り込み）／LLM 埋め込みの3系統へ専用
ファイルハンドラを付けること、WARNING 以上は run ログ（"sherpa" ロガー）にも残ること、INFO 以下は
専用ファイルのみに書かれること、起動時退避（`rotate_and_prune`）が保持数超過分だけを古い順に
削除すること。`configure_logging()` は既定で pytest 実行中（`SHERPA_TEST_DB_ISOLATED`）は
実ファイル操作をしない——本ファイルのテストは `force=True` で明示的にその既定を迂回する。
"""
from __future__ import annotations

import types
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


def test_run_logger_handler_level_is_warning(tmp_path):
    log_setup.configure_logging(force=True, log_dir=tmp_path)
    handlers = _own_handlers("sherpa")
    assert len(handlers) == 1
    assert handlers[0].level == logging.WARNING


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
    assert len(_own_handlers("sherpa")) == 1


def test_process_guard_default_call_configures_only_once(tmp_path, monkeypatch):
    """force なしの呼び出しは `_configured` が立った後は何もしない（プロセスにつき1回だけ効く）。"""
    monkeypatch.delenv("SHERPA_TEST_DB_ISOLATED", raising=False)
    log_setup.configure_logging(log_dir=tmp_path)
    assert list(tmp_path.iterdir()) != []
    dir_b = tmp_path / "b"
    log_setup.configure_logging(log_dir=dir_b)   # 既に _configured=True なので無視される
    assert not dir_b.exists()


# ---- rotate_and_prune(): 起動時退避 ----

def test_rotate_and_prune_archives_nonempty_and_leaves_empty_alone(tmp_path):
    path = tmp_path / "embed.log"
    path.write_text("前回の内容\n", encoding="utf-8")
    log_setup.rotate_and_prune(path, keep=10)
    assert path.read_text(encoding="utf-8") == ""
    archives = [p for p in tmp_path.iterdir() if p.name != "embed.log"]
    assert len(archives) == 1
    assert archives[0].read_text(encoding="utf-8") == "前回の内容\n"

    # 空/不在のログは退避しない。
    path2 = tmp_path / "convert.log"
    log_setup.rotate_and_prune(path2, keep=10)
    assert path2.exists() and path2.read_text(encoding="utf-8") == ""
    assert [p for p in tmp_path.iterdir() if p.name not in ("embed.log", "convert.log")] == archives


def test_rotate_and_prune_keeps_only_newest_n_and_ignores_unrelated_files(tmp_path, monkeypatch):
    path = tmp_path / "libreoffice.log"
    unrelated = tmp_path / "libreoffice-notes.log"
    unrelated.write_text("触らないで", encoding="utf-8")

    # 退避ファイル名は `log_setup._dt.datetime.now()`（秒精度）に依存する——実時間で1秒以上
    # sleep して秒境界をまたぐ代わりに、呼び出しごとに1秒進むフェイクへ差し替える（並び順・
    # 命名規約という検証対象の契約は変えない）。
    import datetime as _dt_real

    class _FakeDateTime(_dt_real.datetime):
        _current = _dt_real.datetime(2026, 1, 1, 0, 0, 0)

        @classmethod
        def now(cls, tz=None):
            value = cls._current
            cls._current += _dt_real.timedelta(seconds=1)
            return value

    # モジュール属性 `_dt` ごと差し替える（`log_setup._dt` は stdlib の datetime モジュールそのもの＝
    # その中の `datetime` を差し替えるとプロセス全体に波及し、他のテストの aware/naive が食い違う）。
    monkeypatch.setattr(log_setup, "_dt", types.SimpleNamespace(datetime=_FakeDateTime, timedelta=_dt_real.timedelta))

    for i in range(4):
        path.write_text(f"run {i}\n", encoding="utf-8")
        log_setup.rotate_and_prune(path, keep=2)

    archives = sorted(p for p in tmp_path.iterdir() if p.name not in ("libreoffice.log", "libreoffice-notes.log"))
    assert len(archives) == 2
    contents = sorted(p.read_text(encoding="utf-8") for p in archives)
    assert contents == ["run 2\n", "run 3\n"]
    assert unrelated.read_text(encoding="utf-8") == "触らないで"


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
    assert [p.name for p in tmp_path.glob("codex-*.log")]      # 自分（回答のワーカー）の codex.log だけ退避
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
                 "/chat/turns/running", "/health/summary"):
        assert f.filter(_access_record(path, 200)) is False, path
        assert f.filter(_access_record(path, 304)) is False, path
        assert f.filter(_access_record(path, 500)) is True, path
        assert f.filter(_access_record(path, 404)) is True, path
    for path in ("/worlds/w1/refresh", "/worlds/w1/status/extra", "/worlds/status", "/ingest/runs",
                 "/ingest/workers/x", "/worlds"):
        assert f.filter(_access_record(path, 200)) is True, path


def test_run_log_over_limit_is_archived_while_the_writer_keeps_appending(tmp_path, monkeypatch):
    monkeypatch.setattr(log_setup, "_MAX_BYTES", 100)
    log = tmp_path / "api.log"
    with open(log, "ab") as writer:          # start.sh と同じ追記モードで開いたまま書き続ける書き手
        writer.write(b"x" * 150 + b"\n")
        writer.flush()
        assert log_setup.rotate_run_log_if_large(log) is True
        writer.write(b"after\n")
        writer.flush()
    archives = [p for p in tmp_path.glob("api-*.log")]
    assert len(archives) == 1 and archives[0].read_bytes() == b"x" * 150 + b"\n"
    assert log.read_bytes() == b"after\n"    # 空にした後も先頭から書かれ、穴あきにならない
    assert log_setup.rotate_run_log_if_large(log) is False


def test_run_log_rotation_keeps_only_ten_generations(tmp_path, monkeypatch):
    monkeypatch.setattr(log_setup, "_MAX_BYTES", 10)
    log = tmp_path / "ingest-worker.log"
    for i in range(13):
        (tmp_path / f"ingest-worker-20260101-0000{i:02d}.log").write_text("old", encoding="utf-8")
    log.write_text("y" * 50, encoding="utf-8")
    assert log_setup.rotate_run_log_if_large(log) is True
    assert len(list(tmp_path.glob("ingest-worker-*.log"))) == 10


def test_total_limit_removes_oldest_archives_but_not_current_logs_or_other_files(tmp_path):
    (tmp_path / "api.log").write_text("c" * 30, encoding="utf-8")
    (tmp_path / "api.pid").write_text("1" * 50, encoding="utf-8")
    (tmp_path / "ingest_worker_active").write_text("s" * 50, encoding="utf-8")
    (tmp_path / "notes-20260101-000000.txt").write_text("n" * 50, encoding="utf-8")
    for name in ("api-20260101-000001.log", "convert-20260101-000002.log", "api-20260101-000003.log"):
        (tmp_path / name).write_text("a" * 40, encoding="utf-8")
    log_setup.prune_run_dir_total(tmp_path, limit=100)       # 合計 150 → 古い順に 2 つ消すと 70
    left = sorted(p.name for p in tmp_path.iterdir())
    assert "api-20260101-000001.log" not in left and "convert-20260101-000002.log" not in left
    assert "api-20260101-000003.log" in left
    assert {"api.log", "api.pid", "ingest_worker_active", "notes-20260101-000000.txt"} <= set(left)
    log_setup.prune_run_dir_total(tmp_path, limit=1)          # 退避済みが尽きても今のログは消さない
    assert (tmp_path / "api.log").exists() and not list(tmp_path.glob("api-2026*.log"))


def test_the_tool_server_watches_only_its_own_run_log_and_leaves_other_logs_alone(tmp_path, monkeypatch):
    monkeypatch.delenv("SHERPA_TEST_DB_ISOLATED", raising=False)
    watched = []
    monkeypatch.setattr(log_setup, "_start_run_log_watcher", watched.append)
    others = ("api.log", "answer-worker.log", "ingest-worker.log", "codex.log", "convert.log", "embed.log", "usage.log")
    for name in others:
        (tmp_path / name).write_text(f"old {name}\n", encoding="utf-8")
    log_setup.configure_logging(log_dir=tmp_path, owner="mcp")
    assert watched == [tmp_path / "mcp.log"]
    assert sorted(p.name for p in tmp_path.glob("*-*-*.log") if p.name not in others) == []
    for name in others:
        assert (tmp_path / name).read_text(encoding="utf-8") == f"old {name}\n", name


def test_the_tool_server_sets_up_its_logging_before_it_serves(monkeypatch):
    from sherpa.mcp_http import __main__ as mcp_main
    order = []
    monkeypatch.setattr(log_setup, "configure_logging", lambda **kw: order.append(("logging", kw.get("owner"))))
    monkeypatch.setattr(mcp_main.uvicorn, "run", lambda *a, **kw: order.append(("serve", kw.get("access_log", True))))
    monkeypatch.setattr(mcp_main, "create_app", lambda port: object())
    mcp_main.main()
    assert order == [("logging", "mcp"), ("serve", True)]
