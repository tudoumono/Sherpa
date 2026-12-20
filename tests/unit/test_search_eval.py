"""検索の比べ（scripts/bench/search_eval.py）の採点と比べの計算を固定する。ES・grep には触れない。"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("bench_search_eval", ROOT / "scripts" / "bench" / "search_eval.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


se = _load()


def _hits(*pairs):
    return [{"doc_id": d, "text": t} for d, t in pairs]


def test_rank_counts_each_document_once_in_first_seen_order():
    hits = _hits(("a.docx", ""), ("a.docx", ""), ("b.xlsx", ""), ("a.docx", ""), ("c.pdf", ""))
    assert se.ranked_docs(hits) == ["a.docx", "b.xlsx", "c.pdf"]
    assert se.first_rank(se.ranked_docs(hits), {"c.pdf", "z"}) == 3
    assert se.first_rank(se.ranked_docs(hits), {"z"}) is None


def test_location_needs_every_term_in_one_hit_of_a_gold_document():
    hits = _hits(("x.md", "旧ポイント移行 廃止"), ("g.xlsx", "旧ポイント移行"), ("g.xlsx", "廃止"),
                 ("h.xlsx", "x"), ("g.xlsx", "F-115 旧ポイント移行 前面: 廃止"))
    assert se.location_rank(hits, {"g.xlsx"}, ["旧ポイント移行", "廃止"]) == 2
    assert se.location_rank(hits[:3], {"g.xlsx"}, ["旧ポイント移行", "廃止"]) is None


def test_same_document_can_rank_first_while_the_matching_fragment_is_below_five():
    q = {"id": "A", "kind": "phrase", "gold": [{"path": "北/規程.md"}], "chunk_terms": ["期限", "翌月"]}
    hits = _hits(("北/規程.md", "期限"), ("南/規程.md", "期限は翌月"), ("北/規程.md", "翌月"),
                 ("北/規程.md", "申請"), ("北/規程.md", "方法"), ("北/規程.md", "期限は翌月"))
    row = se.rank_hits(q, hits)
    assert row["rank"] == row["loc_rank"] == 1
    assert row["loc_hit_rank"] == 6
    assert se.rank_hits(q, hits[:5])["loc_hit_rank"] is None


def test_score_gives_top_k_rates_per_kind_overall_and_location():
    rows = [{"kind": "phrase", "rank": 1}, {"kind": "phrase", "rank": 7}, {"kind": "phrase", "rank": None},
            {"kind": "image", "rank": 15}, {"kind": "shape", "rank": 2, "loc_rank": None},
            {"kind": "shape", "rank": 3, "loc_rank": 3}]
    s = se.score(rows)
    assert s["by_kind"]["phrase"] == {"n": 3, "top5": 1 / 3, "top10": 2 / 3, "top20": 2 / 3}
    assert s["by_kind"]["image"] == {"n": 1, "top5": 0.0, "top10": 0.0, "top20": 1.0}
    assert list(s["by_kind"]) == ["phrase", "image", "shape"]
    assert s["overall"] == {"n": 6, "top5": 3 / 6, "top10": 4 / 6, "top20": 5 / 6}
    assert s["location"] == {"n": 2, "top5": 0.5, "top10": 0.5, "top20": 0.5}
    assert se.score([])["overall"]["top5"] is None


def test_compare_lists_rate_deltas_and_questions_whose_rank_moved():
    def result(ranks, commit):
        rows = [{"id": i, "kind": k, "rank": r} for i, k, r in ranks]
        return {"meta": {"commit": commit, "route": "bm25"}, "questions": rows, "score": se.score(rows)}
    base = result([("A", "image", None), ("B", "image", 4), ("C", "phrase", 1)], "c0")
    head = result([("A", "image", 2), ("B", "image", 4)], "c1")
    cmp = se.compare(base, head)
    assert cmp["rates"]["top5"]["image"] == {"before": 0.5, "after": 1.0, "delta": 0.5}
    assert cmp["rates"]["top5"]["phrase"] == {"before": 1.0, "after": None, "delta": None}
    assert [c["id"] for c in cmp["changed"]] == ["A"] and cmp["changed"][0]["rank"] == [None, 2]
    assert cmp["missing_in_head"] == ["C"]
    assert "50% → 100%（+50）" in se.render_compare_md(cmp)


_META = {"commit": "c" * 40, "world": "w", "files": 1, "ocr": False, "embed": "fake", "k": 50, "max_hits": 50}


def test_degraded_hybrid_is_named_in_tables_and_fails_the_run():
    rows = [{"id": "A", "kind": "phrase", "rank": 1, "reason": "vector_feature_mismatch"},
            {"id": "B", "kind": "phrase", "rank": 2, "reason": "vector_feature_mismatch"}, {"id": "C", "kind": "phrase", "rank": 1}]
    hybrid = se.make_result("hybrid", rows, _META)
    assert hybrid["meta"]["degraded"] == {"vector_feature_mismatch": 2}
    assert "縮退 2 問" in se.render_md(hybrid).splitlines()[0]
    clean = se.make_result("hybrid", [{"id": "A", "kind": "phrase", "rank": 1}], _META)
    assert "縮退" not in se.render_md(clean).splitlines()[0]
    assert se.exit_code([clean]) == 0 and se.exit_code([clean, hybrid]) != 0
    assert "縮退 2 問" in se.render_compare_md(se.compare(clean, hybrid))


def test_compare_warns_when_conditions_differ_or_ingest_failed():
    base_meta = {**_META, "questions_sha256": "q1", "corpus_digest": "d1", "ingest_rc": 0}
    rows = [{"id": "A", "kind": "phrase", "rank": 1}]
    base = se.make_result("bm25", rows, base_meta)
    same = se.compare(base, se.make_result("bm25", rows, base_meta))
    assert same["warnings"] == []
    head = se.make_result("bm25", rows, {**base_meta, "questions_sha256": "q2", "corpus_digest": "d2", "k": 20,
                                         "max_hits": 10, "ingest_rc": 1})
    cmp = se.compare(base, head)
    text = " ".join(cmp["warnings"])
    for word in ("questions_sha256", "corpus_digest", "k", "max_hits", "ingest_rc"):
        assert word in text
    assert "警告" in se.render_compare_md(cmp)


def test_run_meta_carries_corpus_digest_and_ingest_rc(tmp_path):
    q = tmp_path / "q.jsonl"
    q.write_text("{}\n", encoding="utf-8")
    state = {"world": "w", "files": 3, "ocr": True, "embed_dim": 8, "commit": "x", "corpus_digest": "d9", "ingest_rc": 0}
    meta = se.run_meta(state, "fake", 50, 50, q, "c" * 40, False)
    assert meta["corpus_digest"] == "d9" and meta["ingest_rc"] == 0 and meta["questions_sha256"]


def test_run_stops_when_the_ingest_did_not_finish_cleanly(tmp_path, capsys):
    (tmp_path / se.STATE_NAME).write_text(json.dumps({"repo": str(ROOT), "embed": "fake", "ingest_rc": 1}), encoding="utf-8")
    rc = se.main(["run", "--state", str(tmp_path), "--route", "bm25", "--out", str(tmp_path / "out")])
    assert rc == 2 and "取り込み" in capsys.readouterr().out and not (tmp_path / "out").exists()


def test_questions_with_fewer_than_20_documents_are_counted_in_the_table():
    rows = [{"id": "A", "kind": "phrase", "rank": 1, "docs": 7}, {"id": "B", "kind": "phrase", "rank": 1, "docs": 20},
            {"id": "C", "kind": "phrase", "rank": None, "docs": 0}]
    result = se.make_result("bm25", rows, _META)
    assert result["score"]["short_lists"] == 2
    assert "資料が 20 件未満だった問い 2" in se.render_md(result)


def test_run_refuses_k_above_the_es_ceiling(tmp_path, capsys):
    rc = se.main(["run", "--state", str(tmp_path), "--route", "bm25", "--k", "60", "--out", str(tmp_path / "out")])
    assert rc == 2 and "--k" in capsys.readouterr().out


def _ocr_world(tmp_path, monkeypatch, with_observations: bool):
    """画像 1 つと、その OCR の平文だけがある資料フォルダ。DB は届かない宛先にする。"""
    root = Path(os.path.realpath(tmp_path))
    corpus, derived, obs = root / "corpus", root / "derived", root / "observations"
    corpus.mkdir()
    (corpus / "画面.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (corpus / "memo.txt").write_text("画像の外の本文\n", encoding="utf-8")
    world = "search-eval-ocrtest"
    for key in ("SHERPA_OBSERVATION_DIR", "SHERPA_DERIVED_DIR", "SHERPA_PG_DSN", "SHERPA_DISABLE_EMBED"):
        monkeypatch.setenv(key, "")   # 守ること: 消す前に覚えさせる（試験の後に元へ戻す）
        monkeypatch.delenv(key)
    monkeypatch.setattr(sys, "path", list(sys.path))
    tree = obs / world / "ocr-text"
    tree.mkdir(parents=True)
    (tree / "画面.png.ocr.md").write_text(
        "# OCR（画像の中の文字・誤認識がありうる・原本の確定の文字ではない）\n# 原本: 画面.png\n# 内容: sha256:" + "0" * 64
        + "\n# 公開: sha256:" + "1" * 64 + "\n# エンジン: sha256:" + "2" * 64 + "\n## 画像 img-1（画像 sha256:" + "3" * 64
        + "）\n照会画面 SCR-TEST-01\n", encoding="utf-8")
    state = {"world": world, "db": "sherpa_search_eval_ocrtest", "corpus": str(corpus), "derived": str(derived),
             "embed": "system", "embed_dim": 8, **({"observations": str(obs)} if with_observations else {})}
    return state, obs


def test_grep_route_reads_the_ocr_text_from_the_ingest_workdir(tmp_path, monkeypatch):
    state, obs = _ocr_world(tmp_path, monkeypatch, True)
    se._prepare(state, ROOT, "system")
    assert os.environ["SHERPA_OBSERVATION_DIR"] == str(obs)
    monkeypatch.setenv("SHERPA_PG_DSN", "postgresql://invalid:1/none")
    hits, _ = se._search("grep", {"grep": "SCR-TEST-01"}, state, 50, 50)
    assert [h["doc_id"] for h in hits] == ["画面.png"]


def test_old_state_without_observations_warns_and_skips_ocr_text(tmp_path, monkeypatch, capsys):
    state, _obs = _ocr_world(tmp_path, monkeypatch, False)
    se._prepare(state, ROOT, "system")
    assert "SHERPA_OBSERVATION_DIR" not in os.environ and "OCR の平文" in capsys.readouterr().out
    monkeypatch.setenv("SHERPA_PG_DSN", "postgresql://invalid:1/none")
    assert se._search("grep", {"grep": "SCR-TEST-01"}, state, 50, 50)[0] == []


def test_grep_route_runs_on_code_whose_grep_has_no_ocr_argument(tmp_path, monkeypatch):
    state, _obs = _ocr_world(tmp_path, monkeypatch, True)
    se._prepare(state, ROOT, "system")
    monkeypatch.setenv("SHERPA_PG_DSN", "postgresql://invalid:1/none")
    from sherpa import grep_tool
    current = grep_tool.grep_search

    def before_ocr_text(query, world="v1", roots=None, max_hits=50, scope_paths=None, deadline=None, layer=None,
                        truncated_docs=None, offset=0, stats=None, *, engine="auto", partial_on_deadline=False):
        return current(query, world, roots, max_hits, scope_paths, deadline, layer, truncated_docs, offset, stats,
                       engine=engine, partial_on_deadline=partial_on_deadline)

    monkeypatch.setattr(grep_tool, "grep_search", before_ocr_text)
    assert [h["doc_id"] for h in se._search("grep", {"grep": "画像の外の本文"}, state, 50, 50)[0]] == ["memo.txt"]
    assert se._search("grep", {"grep": "SCR-TEST-01"}, state, 50, 50)[0] == []


def test_vector_route_never_falls_back_to_fulltext(monkeypatch):
    from sherpa import scope_sel
    from sherpa.es import search

    def knn(world, query, scope_paths, k):
        assert (world, query, scope_paths, k) == ("sample", "言い換え", scope_sel.ALL, 5)
        return [], "query_embed_failed"

    monkeypatch.setattr(search, "search_knn_only", knn)
    assert se._search("vector", {"question": "言い換え"}, {"world": "sample"}, 5, 10) == ([], "query_embed_failed")


def test_group_requires_all_terms_in_one_row(monkeypatch):
    from sherpa.es import reading

    def request(world, method, path, body):
        filters = [c["bool"]["filter"] for c in body["query"]["bool"]["should"]]
        assert filters == [[{"term": {"doc_id": "doc"}}, {"terms": {"chunk_id": ["a", "b"]}}],
                           [{"term": {"doc_id": "copy"}}, {"terms": {"chunk_id": ["a"]}}]]
        assert body["size"] == 3
        return {"hits": {"hits": [{"_source": {"doc_id": doc, "chunk_id": key, "text": value}}
                                  for doc, key, value in [("doc", "a", "上限"), ("doc", "b", "旧規定 廃止"), ("copy", "a", "別資料")]]}}

    monkeypatch.setattr(reading, "index_req", request)
    hits = se._with_chunk_text("world", [{"doc_id": "doc", "chunk_id": "a", "row_group_chunk_ids": ["a", "b"]},
                                          {"doc_id": "copy", "chunk_id": "a"}])
    assert se.location_rank(hits, {"copy"}, ["別資料"]) == 2
    assert se.location_rank(hits, {"doc"}, ["旧規定", "廃止"]) == 1
    assert se.location_rank(hits, {"doc"}, ["上限", "廃止"]) is None
