"""全文検索の反映の失敗が、画面に出す平文と「直前の索引が残る」判定になる。"""
from __future__ import annotations

import pytest

from sherpa.routers.world_admin import run_summary

_OK = {"available": True, "chunks": 5, "error": None}


@pytest.mark.parametrize("err, kept, words", [
    ("insufficient_space", True, "ディスクの空きが足りない"),
    ("analyzer_unavailable", False, "kuromoji"),
    ("alias_swap_unknown", True, "切り替えが終わったか確かめられません"),
    ("clone_failed", True, "複製できませんでした"),
    ("verify_failed", True, "件数が合わなかった"),
    ("alias_swap_failed", True, "受け付けられませんでした"),
    ("es_overloaded", True, "空き・メモリが足りない"),
    ("memory_short", True, "空き・メモリが足りない"),
    ("fill_unavailable", False, "補充を実行できませんでした"),
    ("fill_count_failed", False, "残っている件数を確認できませんでした"),
    ("count_failed", True, "件数を確かめられなかった"),
    ("search_failed", True, "調べられなかった"),
    ("meta_update_failed", True, "更新の印を書けなかった"),
    ("index_stale", True, "今の資料と合っていなかった"),
    ("embedding_failed", True, "AI の処理が終わらなかった"),
    ("embed_model_unconfirmed", True, "後回しにせず"),
    ("chunk_read_failed", True, "本文を読めなかった"),
    ("es_unreachable", True, "状態を確かめられなかった"),
    ("index_missing", False, "索引が見つからなかった"),
])
def test_new_es_failures_have_plain_text_and_index_kept(err, kept, words):
    state, text, is_kept = run_summary._es_reflect_state([{"available": True, "error": err}, _OK], None)
    assert state == "failed" and words in text and is_kept is kept


def test_insufficient_space_shows_how_much_to_free():
    latest = {"available": True, "error": "insufficient_space", "shortfall_bytes": 3 * 1024 ** 3}
    _, text, _ = run_summary._es_reflect_state([latest, _OK], None)
    assert "あと約 3.0 GB 空けてください" in text


def test_worker_summary_keeps_shortfall_bytes():
    from sherpa.ingest.runs import es_step
    out = es_step._es_summary({"available": True, "error": "insufficient_space", "shortfall_bytes": 7})
    assert out["shortfall_bytes"] == 7
