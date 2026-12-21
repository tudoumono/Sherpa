"""`web/ingest-summary.js` の `summaryText`（取り込み状況の要約行）を実ファイルから抽出して node で
直接実行し固定する（`tests/unit/test_ingest_js_reason_text.py` と同じ「node 不在なら skip」流儀・
DOM/`Sherpa` 名前空間には依存しない純粋関数のため `esc` だけ最小スタブを与える）。
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]
INGEST_JS = ROOT / "web" / "ingest-summary.js"

_BASE_S = {
    "indexed": 5, "office_md": 0, "skipped_office": 0, "office_failed": 0,
    "analyzer_declined_as_document": 0, "analyzer_declined": 0, "skipped_other": 0,
    "graph_nodes": 3, "es_chunks": None,
    "counts_as_of": "2026-01-01T00:00:00+00:00", "unreachable_as_text": 4,
}


def _extract_summary_text() -> str:
    """`function summaryText(s, brief = false) {` から閉じ括弧までを切り出す。"""
    src = INGEST_JS.read_text(encoding="utf-8")
    start = src.index("function summaryText(s, brief = false) {")
    end = src.index("\n}", start) + len("\n}")
    return src[start:end]


def _run_summary_text(s: dict) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node が見つからない（summaryText 振る舞いテストは対象外）")
    stub = "function esc(x){ return String(x); }\n"
    script = stub + _extract_summary_text() + (
        f"\nconsole.log(JSON.stringify(summaryText({json.dumps(s)})));"
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, f"node 実行に失敗:\nSTDOUT={result.stdout}\nSTDERR={result.stderr}"
    return json.loads(result.stdout)


def test_unreachable_as_text_shown_when_counted():
    """集計時刻（`counts_as_of`）がある＝実測なら件数を出す。"""
    out = _run_summary_text(_BASE_S)
    assert "本文が読めず対象外 4 件" in out


def test_unreachable_as_text_hidden_when_not_counted():
    """`counts_as_of` が無い（未集計・旧形式集計の欠落補完中）ときは、その値が非ゼロでも件数を
    出さない——未集計を「対象外 0 件／N 件」と誤解させない（画面側の表示分岐）。"""
    s = {**_BASE_S, "counts_as_of": None}
    out = _run_summary_text(s)
    assert "本文が読めず対象外" not in out


def test_unreachable_as_text_hidden_when_zero_even_if_counted():
    """実測で0件なら（従来どおり）行自体を出さない——「未集計」と「実測0件」はどちらも件数の
    行を出さない点は同じだが、`countsAsOfNote` 側の「（未集計）」有無で区別が付く。"""
    s = {**_BASE_S, "unreachable_as_text": 0}
    out = _run_summary_text(s)
    assert "本文が読めず対象外" not in out


def _run_status_alerts(s: dict) -> list:
    node = shutil.which("node")
    if not node:
        pytest.skip("node が見つからない（statusAlertMessages 振る舞いテストは対象外）")
    src = INGEST_JS.read_text(encoding="utf-8")
    start = src.index("function statusAlertMessages(s) {")
    end = src.index("\n}", start) + len("\n}")
    script = src[start:end] + f"\nconsole.log(JSON.stringify(statusAlertMessages({json.dumps(s)})));"
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, f"node 実行に失敗:\nSTDOUT={result.stdout}\nSTDERR={result.stderr}"
    return json.loads(result.stdout)


def test_status_alerts_tell_partial_relations_and_rebind_outcomes_apart():
    """関係の一部欠け・参照先の変更の戻せた／戻せなかったを、取り込みの状態の注意で別々の文で出す。"""
    partial = _run_status_alerts({"last_run_status": "done", "last_run_warnings": ["plugin_failed"]})
    assert any("関係が一部欠けて" in m and "関係が無いとは言えません" in m and "取り込み直す" in m for m in partial), partial
    rolled_back = _run_status_alerts({
        "last_run_status": "failed", "last_run_warnings": ["rebind_failed_rolled_back"],
        "last_failure_message": "前回の取り込みは失敗しました（参照先を変更できませんでした）"})
    assert any("変更前の状態を保持しています" in m for m in rolled_back), rolled_back
    not_restored = _run_status_alerts({
        "last_run_status": "failed", "last_run_warnings": ["rebind_rollback_failed"],
        "last_failure_message": "前回の取り込みは失敗しました（参照先を変更できませんでした）"})
    assert any("変更前の状態に戻せませんでした" in m and "「今すぐ更新」" in m for m in not_restored), not_restored
    assert not any("変更前の状態を保持しています" in m for m in not_restored)


def test_status_alerts_tell_es_unreachable_with_ingest_done():
    """変更なしの更新で本文検索に届かなかった回は、使えないこと・取り込みは済んだこと・戻れば次の更新で戻ることを出す。"""
    out = _run_status_alerts({"last_run_status": "auto_published_with_flags", "last_run_warnings": ["es_unreachable"]})
    assert any("本文検索を使えません" in m and "取り込みは済んでいます" in m and "次の更新で元に戻ります" in m
               for m in out), out
