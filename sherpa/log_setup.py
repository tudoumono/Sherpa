"""専用ログ・標準エラーと、長く保存するエラー記録の設定。"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import log_files

_SUBSYSTEM_LOGGERS = log_files.SUBSYSTEMS
# このモジュールが付けた handler の目印（二重登録ガード）
_HANDLER_MARK = "_sherpa_log_setup"

_configured = False


def run_dir() -> Path:
    """ログ・pid の置き場（環境変数 RUN_DIR・既定 `<Sherpa のフォルダ>/data/run`）。相対パスは Sherpa のフォルダ基準（scripts/lib/run-common.sh と同じ）。"""
    root = Path(__file__).resolve().parents[1]
    raw = os.environ.get("RUN_DIR", "").strip()
    if not raw:
        return root / "data" / "run"
    p = Path(raw)
    return p if p.is_absolute() else root / p


def _warn_legacy_log_dir(base: Path) -> None:
    if os.environ.get("SHERPA_LOG_DIR"):
        print(f"SHERPA_LOG_DIR はもう使いません。ログは {base} に書きます", file=sys.stderr)


class _SkipSubsystemBelowError(logging.Filter):
    """専用ログ（`_SUBSYSTEM_LOGGERS`）のロガーが出した ERROR 未満の行を run ログに出さない（専用ファイルにだけ残る）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR:
            return True
        if record.levelno < logging.WARNING:
            return record.name == "sherpa.operations"
        return not any(record.name == name or record.name.startswith(name + ".")
                       for name, _filename in _SUBSYSTEM_LOGGERS.values())


def _make_run_log_handler() -> logging.Handler:
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.INFO)
    handler.addFilter(_SkipSubsystemBelowError())
    handler.setFormatter(_RequestFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    setattr(handler, _HANDLER_MARK, True)
    return handler


_operation = ContextVar("log_operation", default="")


@contextmanager
def operation(name, **ids):
    """同じ処理のログに、回答と会話、または取り込みの識別子を付ける。"""
    logger = logging.getLogger("sherpa.operations")
    fields = " ".join(f"{k}={v}" for k, v in ids.items() if v is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(v)))
    token = _operation.set(fields)
    start = time.monotonic()
    try:
        logger.info("%sを開始しました", name)
        yield
    finally:
        _operation.reset(token)
        logger.info("%sを終了しました elapsed=%.3fs %s", name, time.monotonic() - start, fields)


class _RequestFormatter(logging.Formatter):
    def format(self, record):
        text = super().format(record)
        if fields := _operation.get():
            text += " " + fields
        request_id = getattr(record, "request_id", "-")
        if request_id != "-" and f"request_id={request_id}" not in text:
            return f"{text} request_id={request_id}"
        return text


class _FileHandler(logging.Handler):
    def __init__(self, path, level):
        super().__init__(level)
        self.path = path
        self.setFormatter(_RequestFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        setattr(self, _HANDLER_MARK, True)

    def emit(self, record):
        try:
            data = (self.format(record) + "\n").encode("utf-8", errors="backslashreplace")
            log_files.append(self.path, data)
        except OSError:
            pass  # append が管理画面へ通知する
        except Exception:  # noqa: BLE001  ログの整形失敗を呼び出し元へ返さない
            log_files.notice(self.path.parent, "write")


def _has_own_handler(logger: logging.Logger) -> bool:
    return any(getattr(h, _HANDLER_MARK, False) for h in logger.handlers)


def _reset_marked_handlers(logger: logging.Logger) -> None:
    for h in list(logger.handlers):
        if getattr(h, _HANDLER_MARK, False):
            logger.removeHandler(h)
            try:
                h.close()
            except OSError:
                pass


def configure_logging(*, log_dir: Path | str | None = None, force: bool = False, rotate: bool = True,
                      owner: str = "web") -> None:
    """起動時に各ログを配線する。同日の再起動では非空ログにも追記する。"""
    global _configured
    if _configured and not force:
        return
    if os.environ.get("SHERPA_TEST_DB_ISOLATED") and not force:
        _configured = True
        return

    base = Path(log_dir) if log_dir is not None else run_dir()
    _warn_legacy_log_dir(base)
    logging.getLogger("sherpa.operations").setLevel(logging.INFO)
    for name in ("sherpa", "uvicorn.error"):
        logger = logging.getLogger(name)
        if force:
            _reset_marked_handlers(logger)
        if not _has_own_handler(logger):
            if name == "sherpa":
                logger.addHandler(_make_run_log_handler())
            logger.addHandler(_FileHandler(base / "errors.log", logging.ERROR))

    for logger_name, filename in _SUBSYSTEM_LOGGERS.values():
        logger = logging.getLogger(logger_name)
        if force:
            _reset_marked_handlers(logger)
        elif _has_own_handler(logger):
            continue
        path = base / filename
        try:
            log_files.append(path, b"")
        except OSError:
            pass
        logger.addHandler(_FileHandler(path, logging.NOTSET))
        logger.setLevel(logging.INFO)
        logger.propagate = True

    _attach_access_log_noise_filter()
    _reformat_uvicorn_handlers()
    _configured = True


# uvicorn の access ログから落とす、画面が定期的に問い合わせるパス（成功の行だけ。他の API の行は残す）
_ACCESS_LOG_DROP_PATHS = frozenset({
    "/healthz", "/notifications", "/ingest/workers", "/chat/turns/running", "/health/summary",
    "/admin/ops/background",
})
_ACCESS_LOG_DROP_PATTERNS = (re.compile(r"^/worlds/[^/]+/status$"),)


class _AccessLogNoiseFilter(logging.Filter):
    """uvicorn.access の定型メッセージから、`_ACCESS_LOG_DROP_PATHS`・`_ACCESS_LOG_DROP_PATTERNS` への成功応答だけを落とす。エラー応答（4xx/5xx）や想定外の args は残す。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        path, status = args[2], args[4]
        if not isinstance(path, str) or not isinstance(status, int):
            return True
        if not (200 <= status < 300 or status == 304):
            return True
        bare = path.split("?", 1)[0]
        return not (bare in _ACCESS_LOG_DROP_PATHS or any(p.match(bare) for p in _ACCESS_LOG_DROP_PATTERNS))


def _reformat_uvicorn_handlers() -> None:
    """uvicorn のロガー（access/error）の既存ハンドラのフォーマッタを、サブシステムログと同じ時刻付き書式へ差し替える（ハンドラの付け外しはしない）。"""
    fmt = _RequestFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        for h in logging.getLogger(name).handlers:
            h.setFormatter(fmt)


def _attach_access_log_noise_filter() -> None:
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessLogNoiseFilter) for f in logger.filters):
        logger.addFilter(_AccessLogNoiseFilter())


def _reset_state_for_tests() -> None:
    """テスト専用: プロセスガード（`_configured`）と、このモジュールが付けた handler を全て外す。"""
    global _configured
    _reset_marked_handlers(logging.getLogger("sherpa"))
    _reset_marked_handlers(logging.getLogger("uvicorn.error"))
    for logger_name, _filename in _SUBSYSTEM_LOGGERS.values():
        _reset_marked_handlers(logging.getLogger(logger_name))
    _configured = False
