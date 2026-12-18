"""旧形式 Office の変換の土台。ロガー・直列実行の錠・1 件あたりのタイムアウト・失敗の理由の受け渡し・プロセスグループの停止を持つ。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading

from sherpa.env_int import env_positive

# 専用ログ（sherpa.convert.libreoffice）へルーティングする（`sherpa/log_setup.py` の登録表参照）。office_com（http/direct）のログも同じ系統に乗る。
_log =logging.getLogger("sherpa.convert.libreoffice")

_DEFAULT_TIMEOUT_SEC = 60.0  # 1 件あたりの変換タイムアウト（env SHERPA_LEGACY_TIMEOUT で調整可）


# 直列実行（LibreOffice は同一プロファイルでの並列が不安定・Office COM も並列不可）＝プロセス内で1件ずつ変換する。
_convert_lock = threading.Lock()

# `convert_to_ooxml()` の戻り値契約（`bytes | None`）は変えず、詳しい失敗理由（タイムアウト等）はスレッドローカルな片方向シグナルで伝える。`ensure_ooxml()` が冒頭でクリアしてから `convert_to_ooxml()` を呼ぶので、直前の無関係な呼び出しの残留は混ざらない。
_conversion_failure_ctx = threading.local()


def _note_conversion_failure_reason(reason: str) -> None:
    _conversion_failure_ctx.reason = reason


def take_conversion_failure_reason() -> str | None:
    """直前の `ensure_ooxml()` 呼び出し（同一スレッド）が失敗した詳しい理由（読んだら消費・無ければ None）。

    セットされ得るのは `"timeout"`（libreoffice subprocess・office_com の HTTP/direct の各タイムアウト経路）と `"memory"`（libreoffice がメモリの上限を超えて落ちた）。`derived.build_file` が失敗直後に読み、`legacy_conversion_timeout`／`memory_exceeded` の理由コードを rel 単位の失敗一覧へ残す。バックエンド未設定/未到達は `legacy_exts()` で判別できるのでこの経由は使わない。
    """
    reason = getattr(_conversion_failure_ctx, "reason", None)
    _conversion_failure_ctx.reason = None
    return reason


# 先変換のスレッドが、バッチの失敗の理由（"timeout"／"memory"／"error"）を読むための片方向シグナル。`_run_soffice` が実行のたびに書き直す。
_soffice_failure_ctx = threading.local()


def take_soffice_failure() -> str | None:
    """直前の `_run_soffice()`（同一スレッド）の失敗の理由（読んだら消費・成功なら None）。"""
    reason = getattr(_soffice_failure_ctx, "reason", None)
    _soffice_failure_ctx.reason = None
    return reason


def _is_timeout_error(e: Exception) -> bool:
    """`urllib`/`socket` 由来の例外が実質タイムアウトかを判定する（`stop_kind.is_timeout_exc` を使う）。"""
    from sherpa import stop_kind
    return stop_kind.is_timeout_exc(e)


def _timeout_sec() -> float:
    """1 件あたりの変換タイムアウト秒（env `SHERPA_LEGACY_TIMEOUT`・不正/未設定は既定 60s）。"""
    return env_positive("SHERPA_LEGACY_TIMEOUT", _DEFAULT_TIMEOUT_SEC, float)


def _kill_process_group(proc: subprocess.Popen) -> None:
    """タイムアウトした soffice のプロセスグループを丸ごと停止する（wrapper→soffice.bin の子孫を含む）。

    `os.killpg` で一括 SIGKILL し、既に終了済み（`ProcessLookupError`）は握る。kill 後にパイプを読み切ってから wait する（zombie 化防止）。
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.communicate(timeout=5)
    except Exception:
        proc.wait()
