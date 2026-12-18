"""テキスト・コードの先頭バイトの読み取り。"""
from __future__ import annotations

import os
from typing import Callable

from .. import redact_keys, text_encoding
from . import base


# ---- 先頭バイト（テキスト・コード共通の軽量プレビュー）----

_FILE_HEAD_DEFAULT = 65536


def file_head(f, max_bytes: int = _FILE_HEAD_DEFAULT,
             clean: Callable[[str], str] | None = None) -> dict:
    """先頭 max_bytes バイトを UTF-8 / CP932 / EUC-JP で返す。不正・途中で切れた文字は置換する。
    符号化の判定は先頭の最大 DETECT_CAP_BYTES を対象に、返却量とは独立に行う（max_bytes を超える範囲を読むことがある）。
    clean は返却対象の全文に適用する（max_bytes の境界をまたぐ秘密は未読）。渡された f はこの関数が閉じる。
    """
    if base._too_big_fd(f):
        base._close_quiet(f)
        return dict(base._SIZE_ERROR)
    try:
        cap = max(1, int(max_bytes or _FILE_HEAD_DEFAULT))
    except (TypeError, ValueError):
        cap = _FILE_HEAD_DEFAULT
    try:
        size = os.fstat(f.fileno()).st_size
        enc = text_encoding.detect_fd(f.fileno())
        f.seek(0)
        raw = f.read(cap)
    except OSError:
        # 固定の理由コード（呼び出し元が `backend_failures["read_io"]` へ反映する）
        base._close_quiet(f)
        return {"error": "ファイルを開けませんでした", "error_code": "read_io_failed"}
    base._close_quiet(f)
    text = text_encoding.decode(raw, enc)
    if clean is not None and text:
        # 部品の他の読み取り関数と同じ経路に揃え、全文を 1 回で伏せ字にする
        text = redact_keys.KeyBlockRedactor(clean)(text)
    return {"size": size, "text": text, "truncated": size > len(raw)}
