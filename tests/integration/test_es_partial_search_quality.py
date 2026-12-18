"""ES の部分更新と全体の作り直しの検索品質の比較（実 ES・実 DB）。ES・DB が無ければ SKIP。

同じ資料フォルダの同じ変更の列を、資料フォルダ A は部分更新（`es.partial.update_world`）で、資料フォルダ B は毎回の全体の作り直し（`build.index_world`）で入れ、
同じ質問の組で BM25 の検索結果を比べる。許さない: 検索漏れ・削除済み文書の残り・古い本文の混入・重要な根拠（重要度「高」の文書）の取得率の低下。
許す: 順位の軽い違い（削除済みの断片が残るぶん語の統計が違う）。A と B は同じ資料フォルダの木・派生の置き場を見る。文書は架空。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from sherpa import es_publish, worlds
from sherpa.es import base, build, indices, search
from sherpa.es import partial as es_partial
from tests._replace_row import offline_row, row_for
from sherpa import scope_sel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from _es_partial_world import World, seed_world  # noqa: E402

pytestmark = pytest.mark.slow

_QUERIES = ("JOB-0003", "ITM-005", "手順書", "設計書 段落", "受注番号", "画像から読んだ文字", "書き換えた", "旧い語")
_K = 50


@pytest.fixture
def env(monkeypatch, tmp_path):
    if not base.available():
        pytest.skip("ES 未起動")
    tag = tmp_path.name[-8:].lower()
    a, b = f"esp-part-{tag}", f"esp-full-{tag}"
    try:
        row = row_for(a)
    except Exception as e:
        pytest.skip(f"DB 未接続: {type(e).__name__}")
    from _world_registry import register_test_world
    for w in (a, b):
        register_test_world(w)
    world = World(tmp_path)
    monkeypatch.setattr(worlds, "world_dir", lambda w: world.wd if w in (a, b) else None)
    monkeypatch.setattr(worlds, "derived_dir", lambda w: tmp_path / "derived" / "esp")   # A と B は同じ派生を見る
    for w in (a, b):
        es_publish.delete_world(w, row=offline_row(w))
    yield world, a, b, row
    for w in (a, b):
        indices._building.pop(w, None)
        es_publish.delete_world(w, row=offline_row(w))
    from sherpa.store import db, es_marks
    with db._connect() as c:
        es_marks.drop_world_in(c, a)
        c.execute("DELETE FROM ingest_replacements WHERE kb_id=%s AND world=%s", (db._KB_ID, a))


def _hits(world: str, q: str) -> list:
    hits, reason = search.search(world, q, k=_K, settings={}, vector=False, scope_paths=scope_sel.ALL)
    assert reason is None
    return [h["doc_id"] for h in hits]


def _compare(a: str, b: str, removed: set, important: set) -> None:
    for q in _QUERIES:
        part, full = _hits(a, q), _hits(b, q)
        assert set(part) == set(full), q                                   # 検索漏れも余分な文書も無い
        assert not (set(part) & removed), q                                # 削除済み文書が残らない
        assert len(set(part[:10]) & important) >= len(set(full[:10]) & important), q   # 重要な根拠の取得率が下がらない
        assert all(d in part[:10] for d in full[:3]), q                     # 順位の違いは軽いものだけ


def test_partial_update_finds_the_same_documents_as_the_full_rebuild(env, monkeypatch):
    world, a, b, row = env
    monkeypatch.setattr(es_partial, "CHANGED_DOCS_MAX", 1.01)
    monkeypatch.setattr(es_partial, "DELETED_CHUNKS_MAX", 1.01)
    seed_world(world, n_text=20, n_office=10)
    world.text("手順/t07.md", ["旧い語 は書き換える前だけにある"])
    world.importance("設計", "o0[0-4].docx: 高  # 大事な設計書")
    assert es_partial.update_world(a, content_sig="s0", row=row)["update"]["mode"] == "full"
    removed: set = set()
    steps = [
        lambda: world.text("手順/t07.md", ["書き換えた 手順書 の本文"]),
        lambda: world.office("設計/o02.docx", ["設計書 段落 書き換えた", "画像から読んだ文字 受注番号 ORD-0001"]),
        lambda: (world.remove("手順/t03.md"), removed.add("手順/t03.md")),
        lambda: (world.move("設計/o06.docx", "移した/o06.docx"), removed.add("設計/o06.docx")),
        lambda: world.importance("手順", "t1*.md: 高  # 大事な手順書"),
        lambda: world.text("手順/新.md", ["受注番号 ORD-0002 を追加した 手順書"]),
    ]
    for i, step in enumerate(steps, start=1):
        step()
        res = es_partial.update_world(a, content_sig=f"s{i}", row=row)
        assert res.get("error") is None and res["update"]["mode"] == "partial", res
        assert build.index_world(b, content_sig=f"s{i}", row=offline_row(b)).get("error") is None
        important = {d for d in world.docs() if d.startswith("設計/o0") and d[len("設計/o0")] in "01234"}
        important |= {d for d in world.docs() if i >= 5 and d.startswith("手順/t1")}
        _compare(a, b, removed, important)
    assert _hits(a, "旧い語") == []                                         # 古い本文が混ざらない
