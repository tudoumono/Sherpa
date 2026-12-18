"""`web/ingest-ocr.js` の `ocrRemainingHtml`（状態の欄の OCR の段）を node で直接実行し、状態ごとの文言を固定する。
（`tests/unit/test_ingest_js_summary_text.py` と同じ「node 不在なら skip」の流儀）
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]
OCR_JS = ROOT / "web" / "ingest-ocr.js"

_READING = {
    "counted": True, "shown": True, "enabled": True, "scan_pages": 340, "embedded_images": 5120,
    "counting": False, "workers": 2, "samples": 40, "min_samples": 5,
    "seconds_per_item": 4.2, "eta_seconds": 11400.0,
}


def _html(r) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node が見つからない（OCR の段の振る舞いテストは対象外）")
    script = OCR_JS.read_text(encoding="utf-8") + f"\nconsole.log(JSON.stringify(ocrRemainingHtml({json.dumps(r)})));"
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, f"node 実行に失敗:\nSTDOUT={result.stdout}\nSTDERR={result.stderr}"
    return json.loads(result.stdout)


def test_reading_shows_counts_time_and_order_note():
    out = _html(_READING)
    assert "画像の文字の読み取り（OCR）" in out
    assert "残り スキャンのページ 340 件・貼られた画像 5,120 件" in out
    assert "あと約 3 時間 10 分（1 枚 4.2 秒・ワーカー 2 本で計算）" in out
    assert "ほかの資料フォルダの分と順番に読みます。スキャンのページから先に読みます。" in out


def test_done_share_and_unreadable_count_are_shown():
    out = _html({**_READING, "done": 1234, "failed": 12})
    assert "済み 1,234 件（全体の 18%）・残り スキャンのページ 340 件・貼られた画像 5,120 件・読めなかった 12 件" in out
    left0 = _html({**_READING, "scan_pages": 0, "embedded_images": 0, "eta_seconds": None, "done": 99, "failed": 1})
    assert "済み 99 件（全体の 99%）・残りはありません・読めなかった 1 件" in left0
    assert "読めなかった" not in _html({**_READING, "done": 3, "failed": 0})


def test_without_enough_samples_time_is_not_shown():
    out = _html({**_READING, "samples": 3, "seconds_per_item": None, "eta_seconds": None})
    assert "かかる時間は、この機械で何枚か読んだ後に出します。" in out
    assert "あと約" not in out


def test_ocr_off_shows_counts_and_note_without_time():
    out = _html({**_READING, "enabled": False, "eta_seconds": None})
    assert "残り スキャンのページ 340 件" in out
    assert "OCR は止めています。入れると読み始めます。" in out
    assert "あと約" not in out and "何枚か読んだ後" not in out


def test_no_worker_says_time_cannot_be_shown():
    out = _html({**_READING, "workers": 0, "eta_seconds": None})
    assert "OCR のワーカーが動いていないため、かかる時間は出せません。" in out
    assert "あと約" not in out


def test_counting_marks_counts_as_partial():
    out = _html({**_READING, "counting": True})
    assert "貼られた画像 5,120 件（まだ数えている途中）" in out


def test_nothing_left():
    out = _html({**_READING, "scan_pages": 0, "embedded_images": 0, "eta_seconds": 0.0})
    assert "残りはありません" in out and "残り スキャンのページ" not in out


def test_under_a_minute():
    out = _html({**_READING, "scan_pages": 1, "embedded_images": 0, "eta_seconds": 2.1})
    assert "あと約 1 分未満" in out


def test_hidden_and_uncounted():
    assert _html({**_READING, "shown": False}) == ""
    assert "残りの件数を数えられませんでした。" in _html({"counted": False})
    assert _html(None) == ""


def test_counting_with_nothing_counted_yet_shows_no_time():
    out = _html({**_READING, "scan_pages": 0, "embedded_images": 0, "counting": True, "eta_seconds": None})
    assert "（まだ数えている途中）" in out and "かかる時間は、数え終わった後に出します。" in out
    assert "あと約" not in out and "何枚か読んだ後" not in out
