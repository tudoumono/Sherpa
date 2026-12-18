"""ES の部分更新（`es.partial.update_world`）の性質: 追加・変更・削除・移動・OCR の公開・重要度の変更を乱数で組んだ操作の列について、
部分更新の後の断片の集合（`_id`・本文・ベクトル）が、同じ資料フォルダを全体の作り直しで入れた索引と一致する。
公開中の索引へは書かず、複製の中で入れ替えて別名を付け替える。外部境界（ES・控えの表・埋め込み）だけ差し替える。
"""
from __future__ import annotations

import random

import pytest

from sherpa.es import partial as es_partial
from _es_partial_world import Harness, WORLD, seed_world


_KINDS = ("add_text", "add_office", "edit_text", "edit_office", "ocr", "delete", "move", "importance")


def _op(h: Harness, rng: random.Random, step: int, kind: str | None = None) -> str:
    w = h.world
    docs = w.docs()
    texts = [d for d in docs if d.endswith(".md")]
    offices = [d for d in docs if d.endswith(".docx")]
    kind = kind or rng.choice(_KINDS)
    if kind == "add_text":
        w.text(f"手順/新{step}_{rng.randrange(1000)}.md", [f"追加の手順 {step} 行 {j}" for j in range(rng.randrange(1, 60))])
    elif kind == "add_office":
        w.office(f"設計/新{step}_{rng.randrange(1000)}.docx", [f"追加の設計 {step} 段落 {j}" for j in range(rng.randrange(1, 4))])
    elif kind == "edit_text" and texts:
        w.text(rng.choice(texts), [f"書き換えた手順 {step} 行 {j}" for j in range(rng.randrange(1, 90))])
    elif kind == "edit_office" and offices:
        w.office(rng.choice(offices), [f"書き換えた設計 {step} 段落 {j}" for j in range(rng.randrange(1, 5))])
    elif kind == "ocr" and offices:
        rel = rng.choice(offices)
        paras = [ln for ln in (w.rag / (rel + ".rag.md")).read_text(encoding="utf-8").splitlines()
                 if ln and not ln.startswith(("<!--", "#"))]
        w.office(rel, [*paras, f"画像から読んだ文字 {step} 受注番号 ORD-{step:04d}"])
    elif kind == "delete" and docs:
        w.remove(rng.choice(docs))
    elif kind == "move" and docs:
        rel = rng.choice(docs)
        w.move(rel, f"移した/{step}_{rel.rsplit('/', 1)[-1]}")
    elif kind == "importance":
        w.importance(rng.choice(["手順", "設計"]), f"{rng.choice(['*.md', '*.docx', '*'])}: {rng.choice(['高', '中', '低', 'なし'])}  # 理由{step}")
    return kind


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_partial_update_equals_full_rebuild_for_random_changes(monkeypatch, tmp_path, seed):
    monkeypatch.setattr(es_partial, "CHANGED_DOCS_MAX", 1.01)     # 境目は別の試験で確かめる。ここでは毎回部分更新を通す
    monkeypatch.setattr(es_partial, "DELETED_CHUNKS_MAX", 1.01)
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    first = h.update("sig0")
    assert first["update"] == {"mode": "full", "reason": "marks_missing"}
    rng = random.Random(seed)
    kinds: list = []
    for step in range(1, len(_KINDS) + 3):
        kinds += [_op(h, rng, step, _KINDS[step % len(_KINDS)])] + [_op(h, rng, step) for _ in range(rng.randrange(0, 3))]
        live_before = h.es.aliases[h.es.alias]
        h.es.bulk_to.clear()
        res = h.update(f"sig{step}")
        assert res.get("error") is None and res["update"]["mode"] == "partial", res
        assert live_before not in h.es.indices and live_before not in h.es.bulk_to   # 公開中の索引には書かず、付け替えの後に消した
        full = h.rebuild(f"sig{step}")
        assert h.es.chunks() == full.chunks(), (step, kinds)
        assert res["chunks"] == len(full.chunks())
    assert set(_KINDS) <= set(kinds)


def test_partial_update_replaces_only_the_changed_document(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    h.update("sig0")
    before = dict(h.es.chunks())
    h.world.text("手順/t03.md", ["書き換えた 1 行だけ"])
    res = h.update("sig1")
    assert res["update"]["mode"] == "partial" and res["update"]["changed"] == 1
    now = h.es.chunks()
    assert {i for i in now if not i.startswith("手順/t03.md#")} == {i for i in before if not i.startswith("手順/t03.md#")}
    assert {i: b["text"] for i, b in now.items() if i.startswith("手順/t03.md#")} == {"手順/t03.md#1": "書き換えた 1 行だけ"}
    meta = h.es.indices[h.es.aliases[h.es.alias]]["meta"]
    assert meta["content_sig"] == "sig1" and meta["doc_count"] == len(now)
    assert h.marks.sets[WORLD]["index"] == h.es.aliases[h.es.alias]


def test_moved_and_deleted_documents_leave_no_chunks(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world, n_text=30)
    h.update("sig0")
    h.world.move("設計/o01.docx", "移した/o01.docx")
    h.world.remove("手順/t05.md")
    res = h.update("sig1")
    assert res["update"]["mode"] == "partial"
    ids = {b["doc_id"] for b in h.es.chunks().values()}
    assert "設計/o01.docx" not in ids and "手順/t05.md" not in ids and "移した/o01.docx" in ids


def test_unreadable_text_and_missing_vectors_match_the_full_rebuild(monkeypatch, tmp_path):
    """読めない文書の扱い・粗くした件数の要約・前に取れなかったベクトルを、全体の作り直しとそろえる。"""
    from sherpa import embeddings
    from sherpa.es import embed_fill
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    h.update("sig0")
    real = embeddings.embed
    monkeypatch.setattr(embeddings, "embed", lambda ts, ec, **kw: None)   # 送り先が使えない（再送を使い切った）
    h.world.text("手順/t02.md", ["埋め込みが取れない間に書き換えた"])
    h.world.text("手順/空.md", ["   "])
    down = h.update("sig1")
    assert down.get("error") is None and down["update"]["mode"] == "partial"
    assert down["vectors_missing"] >= 1 and down["rag_degraded_by_reason"] == {"empty_text": 1}
    monkeypatch.setattr(embeddings, "embed", real)
    embed_fill._embed_failed_at.clear()
    h.world.text("手順/t04.md", ["埋め込みが戻ってから書き換えた"])
    up = h.update("sig2")
    assert up["update"]["mode"] == "partial" and up.get("vectors_missing", 0) == 0
    assert h.es.chunks() == h.rebuild("sig2").chunks()
