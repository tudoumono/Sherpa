"""配布した見本だけを使い、画像の準備・推論・読み取り結果を確認する。"""
from __future__ import annotations

import errno
import unicodedata
from pathlib import Path

from ..check_steps import step
from . import ocr_input, ocr_router
from .ocr_errors import OCRStartupError

_SAMPLES = Path(__file__).with_name("ocr_samples")
EXPECTED = {"image": "りんご APPLE 246", "pdf": "みどり GREEN 357"}
_TEXT_LIMIT = 120


def _normalize(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).upper().split())


def run_sample(kind, engine, on_tick, timeout_seconds):
    expected = EXPECTED[kind]
    labels = ["PDF の1ページ目の画像化" if kind == "pdf" else "見本画像の読み込み", "OCR の実行", "文字の照合"]
    stages = [step(label, "skipped", "未実施です。") for label in labels]

    def stop(index, reason, status="ng"):
        stages[index] = step(labels[index], status, reason)
        return {"status": status, "stages": stages, "reason": reason}

    on_tick()
    try:
        sample = _SAMPLES / ("scan.pdf" if kind == "pdf" else "image.png")
        if _SAMPLES.is_symlink() or sample.is_symlink() or not sample.is_file():
            return stop(0, "配布見本を開けません。アプリとワーカーの更新状態を確認してください。")
        if kind == "pdf":
            profile = {**ocr_router.PAGE_RENDER_PROFILE, "page_1_based": 1}
            image = ocr_input._render_pdf_page(sample, profile)
        else:
            image = sample.read_bytes()
    except Exception:
        return stop(0, f"{labels[0]}に失敗しました。")
    stages[0] = step(labels[0], "ok", f"見本を準備しました。期待する文字は「{expected}」です。")

    # 停止・心拍の例外はワーカーに返す。
    ticking = False

    def tick():
        nonlocal ticking
        ticking = True
        on_tick()
        ticking = False

    tick()
    try:
        result = engine.predict_monitored(image, media_type="image/png", timeout_seconds=timeout_seconds, on_tick=tick)
        text = " ".join(line.text for line in result.observations).strip()
    except Exception as exc:
        if ticking:
            raise
        if isinstance(exc, OCRStartupError):
            detail = {
                errno.EROFS: "読み取り専用の場所に書き込もうとしました。一時領域を確認してください。",
                errno.ENOSPC: "保存先の空き容量が不足しています。",
                errno.EACCES: "アクセスが拒否されました。モデルと一時領域の権限を確認してください。",
            }.get(exc.os_error, "モデルと実行環境を確認してください。")
            return stop(1, "OCR の初期化に失敗しました。文字認識は未実施です。" + detail)
        if isinstance(exc, TimeoutError):
            return stop(1, "制限時間内に読み取り結果が返りませんでした。", "incomplete")
        return stop(1, "OCR の実行に失敗しました。")
    tick()
    shown = text[:_TEXT_LIMIT] + ("…" if len(text) > _TEXT_LIMIT else "")
    stages[1] = step(labels[1], "ok", f"読み取り結果は「{shown}」です。" if shown else "文字を検出しませんでした。")
    matched = _normalize(text) == _normalize(expected)
    reason = f"「{expected}」を読み取れました。" if matched else f"読み取り結果が「{expected}」と一致しません。"
    status = "ok" if matched else "ng"
    stages[2] = step(labels[2], status, reason)
    return {"status": status, "stages": stages, "reason": reason, "sample_expected": expected}
