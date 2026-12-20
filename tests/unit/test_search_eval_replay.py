"""架空の検索順位を保存し、外部サービスなしで経路の比較を確かめる。"""
from __future__ import annotations

import json

from scripts.bench import search_eval as se
from scripts.bench import search_replay as replay


def _save(tmp_path, questions, route, rows, **changes):
    state = {"world": "sample", "corpus_digest": "sample", "ingest_rc": 0}
    meta = se.run_meta(state, "fake", 50, 50, questions, "c" * 40, False)
    result = se.make_result(route, rows, {**meta, **changes})
    path = tmp_path / f"{route}.json"
    path.write_text(json.dumps(result), encoding="utf-8")
    return str(path)


def _questions(tmp_path, *questions):
    path = tmp_path / "questions.jsonl"
    path.write_text("".join(json.dumps(q) + "\n" for q in questions), encoding="utf-8")
    return path


def test_replay_compares_the_same_questions_without_filling_missing_routes_or_degraded_hits(tmp_path, capsys):
    direct = {"id": "A", "kind": "phrase", "variant": "direct", "question": "返金の期限は？",
              "grep": "返金", "gold": [{"path": "北/返金規程.md"}]}
    paraphrase = {**direct, "id": "B", "variant": "paraphrase", "question": "いつまでお金を戻せる？", "grep": "お金を戻す"}
    other = {"id": "C", "kind": "phrase", "question": "障害時の連絡先は？",
             "grep": "連絡先", "gold": [{"path": "北/障害時連絡体制.md"}]}
    path = _questions(tmp_path, direct, paraphrase, other)
    hit = se.rank_hits(direct, [{"doc_id": "北/返金規程.md"}])
    miss = se.rank_hits(paraphrase, [])
    grep = _save(tmp_path, path, "grep", [hit, miss])
    hybrid = _save(tmp_path, path, "hybrid", [{**hit, "reason": "hybrid_query_failed"}])
    out = tmp_path / "comparison"
    assert replay.main(["--questions", str(path), grep, hybrid, "--out", str(out)]) == 0
    report = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    groups = report["groups"]
    assert groups["all"]["target"] == 3
    assert groups["direct"]["grep"]["top5"] == 1.0
    assert groups["paraphrase"]["grep"]["top5"] == 0.0
    assert groups["all"]["grep"]["missing"] == 1
    for route in ("bm25", "hybrid"):
        assert groups["all"][route]["top5"] is None
        assert groups["all"][route]["missing"] == 3
        assert groups["all"][route]["other_first"] is None
    assert groups["policy"]["target"] == 2
    assert groups["incident"]["target"] == 0
    assert groups["fragment"]["target"] == 0
    text = capsys.readouterr().out
    assert "未検証" in text and "hybrid_query_failed" in text and "fake" in text


def test_replay_checks_the_whole_path_and_distinguishes_document_and_fragment_positions(tmp_path):
    q = {"id": "I", "kind": "phrase", "variant": "paraphrase", "question": "北の配達が遅れた原因は？",
         "grep": "遅延", "gold": [{"path": "北/障害報告.md"}], "chunk_terms": ["配送遅延", "積雪"]}
    path = _questions(tmp_path, q)
    wrong = {"doc_id": "南/記録/障害報告.md", "text": "配送遅延は積雪のため"}
    same = {"doc_id": "北/別件/障害報告.md", "text": "配送遅延は積雪のため"}
    right = {"doc_id": "北/障害報告.md", "text": "配送遅延は積雪のため"}
    old = se.rank_hits(q, [wrong, same, {**right, "text": "配送遅延"}])
    old.pop("loc_hit_rank")
    grep = _save(tmp_path, path, "grep", [old])
    bm25 = _save(tmp_path, path, "bm25", [se.rank_hits(q, [same, {**right, "text": "配送遅延"}] * 3 + [right])])
    hybrid = _save(tmp_path, path, "hybrid", [se.rank_hits(q, [wrong])])
    out = tmp_path / "comparison"
    assert replay.main(["--questions", str(path), grep, bm25, hybrid, "--out", str(out)]) == 0
    report = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    groups = report["groups"]
    assert groups["incident"]["grep"]["top5"] == 1
    assert groups["incident"]["hybrid"]["top5"] == 0
    assert groups["location"]["grep"]["top5"] == 0
    assert groups["fragment"]["grep"]["top5"] is None
    assert groups["location"]["bm25"]["top5"] == 1
    assert groups["fragment"]["bm25"]["top5"] == 0
    assert groups["fragment"]["bm25"]["top10"] == 1
    assert groups["all"]["bm25"]["other_first"] == 0
    assert groups["all"]["hybrid"]["other_first"] == 1
    assert report["questions"][0]["routes"]["grep"]["other_first"] == {"path": wrong["doc_id"], "rank": 1}
    assert "積雪" not in out.with_suffix(".md").read_text(encoding="utf-8")


def test_replay_refuses_ranks_from_a_different_gold_file(tmp_path, capsys):
    path = _questions(tmp_path, {"id": "A", "gold": [{"path": "北/規程.md"}]})
    grep = _save(tmp_path, path, "grep", [], questions_sha256="other")
    assert replay.main(["--questions", str(path), grep]) == 2
    assert "questions_sha256" in capsys.readouterr().out


def test_replay_refuses_a_matching_fragment_in_another_system(tmp_path, capsys):
    q = {"id": "A", "kind": "phrase", "gold": [{"path": "北/規程.md"}], "chunk_terms": ["期限"]}
    path = _questions(tmp_path, q)
    row = se.rank_hits(q, [{"doc_id": "南/規程.md"}, {"doc_id": "北/規程.md"}, {"doc_id": "東/規程.md"}])
    grep = _save(tmp_path, path, "grep", [{**row, "loc_rank": 3, "loc_hit_rank": 3}])
    assert replay.main(["--questions", str(path), grep]) == 2
    assert "箇所" in capsys.readouterr().out


def test_replay_never_overwrites_input_or_linked_data(tmp_path):
    q = {"id": "A", "kind": "phrase", "gold": [{"path": "東/規程.md"}]}
    path = _questions(tmp_path, q)
    grep = _save(tmp_path, path, "grep", [se.rank_hits(q, [])])
    source = tmp_path / "grep.json"
    data = source.read_bytes()
    (tmp_path / "link.md").hardlink_to(source)
    for name in ("grep", "link"):
        assert replay.main(["--questions", str(path), grep, "--out", str(tmp_path / name)]) == 2
        assert source.read_bytes() == data
    assert not (tmp_path / "link.json").exists()
    assert not (tmp_path / "grep.md").exists()


def test_partial_multi_document_match_is_visible_even_if_first_hit_is_correct(tmp_path):
    q = {"id": "M", "kind": "phrase", "variant": "direct", "question": "判定元は？", "grep": "判定",
         "gold": [{"path": "北/設計.md"}, {"path": "北/check.py"}, {"path": "北/check.py"}]}
    path = _questions(tmp_path, q)
    docs = ["北/設計.md", "南/check.py", "A", "B", "C", "北/check.py"]
    _save(tmp_path, path, "bm25", [se.rank_hits(q, [{"doc_id": d} for d in docs])])
    report = replay.replay(path, [json.loads((tmp_path / "bm25.json").read_text())])
    row = report["questions"][0]["routes"]["bm25"]
    assert row["rank"] == 1 and row["gold_top5"] == ["北/設計.md"]
    assert "| M | 1/2 | 未検証 | 未検証 |" in replay.render_md(report)
