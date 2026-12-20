"""保存した架空の回答と保守評価セットの照合。"""
from __future__ import annotations

import json
from collections import Counter

import pytest
from _internal_data import PUBLIC

from scripts.bench import maint_score as score
from sherpa import answer_shape, citation_marks


@pytest.fixture(scope="module")
def questions():
    return score.load_questions()


def _claim(q, index, *refs):
    return {"text": q["gold"]["claims"][index]["text"], "status": "confirmed", "evidence_refs": list(refs)}


def _answer(*claims, extra=""):
    body = "。".join([c["text"] for c in claims] + [extra])
    return {"completion": "complete", "body": body, "data": {"claims": list(claims)}}


def _path(q, index):
    return q["gold"]["evidence"][index]["path"].removeprefix(q["registered_dir"] + "/")


def test_all_questions_are_scored_separately_without_counting_names_or_paths_as_claims(tmp_path, capsys):
    if PUBLIC:
        with pytest.raises(FileNotFoundError):
            score.load_questions()
        return
    questions = score.load_questions("all")
    lines = []
    for qid, q in questions.items():
        gold = q["gold"]
        answer = {"body": gold["conclusion"], "sources": [{"doc_id": e["path"]} for e in gold["evidence"]]}
        lines.append(json.dumps({"qid": qid, "answer": answer}))
    saved = tmp_path / "answers.jsonl"
    saved.write_text("\n".join(lines), encoding="utf-8")
    assert score.main([str(saved), "--split", "all"]) == 0
    report = json.loads(capsys.readouterr().out)
    rows = report["rows"]
    assert len(rows) == len(questions) == 60
    assert {r["qid"] for r in rows} == set(questions)
    assert set(report["by_split"]) == {"dev", "eval"}
    assert Counter(r["answerability"] for r in rows) == {"answerable": 54, "partial": 3, "unanswerable": 3}
    assert all(r["required"] > 0 and r["supported"] == 0 and r["state"] == "review" for r in rows)
    assert all(r["items"]["found"] == r["items"]["required"] for r in rows if r["kind"] == "impact")


@pytest.mark.skipif(PUBLIC, reason="保守評価セットは内部版のみ")
class TestMaintScore:
    def test_alternative_is_valid_only_for_its_own_claim(self, questions):
        q = questions["SF-01"]
        alt, primary = _path(q, 1) + "#L3", _path(q, 0) + ":13"
        answer = _answer(_claim(q, 0, alt), _claim(q, 1, alt), extra=q["gold"]["conditions"][0]["text"])
        row = score.score_answer(q, answer)
        assert row["supported"] == 1 and row["state"] == "review"
        assert row["claims"][0]["matched_group"] == ["e2"]
        answer["data"]["claims"][1]["evidence_refs"] = [primary]
        row = score.score_answer(q, answer)
        assert row["supported"] == row["required"] == 2 and row["state"] == "matched"

    def test_group_needs_same_claim_sheet_range_and_paragraph(self, questions):
        q = questions["SF-09"]
        rate = _path(q, 0)
        rule = _path(q, 2)
        answer = _answer(_claim(q, 0, rate + ":基本料金!A3:C3", rule + ":段落11"),
                         _claim(q, 1, rate + ":加算!A2:B2"),
                         _claim(q, 2, rate + ":基本料金!A3:C3", rate + ":加算!A2:B2", rule + ":段落3"),
                         extra=q["gold"]["conditions"][0]["text"])
        row = score.score_answer(q, answer)
        assert row["supported"] == 2 and row["claims"][1]["matched_group"] is None
        assert row["conditions"] == [{"kind": "unit", "matched": True}, {"kind": "exception", "matched": False}]
        refs = answer["data"]["claims"][1]["evidence_refs"]
        refs.append(rule + ":段落11")
        assert score.score_answer(q, answer)["supported"] == 3
        refs[0] = rate + ":基本料金!A2:B2"
        assert score.score_answer(q, answer)["supported"] == 2

    @pytest.mark.parametrize("change", ["split", "negate", "wrong_line", "inferred", "unverified", "bare_name"])
    def test_claim_and_source_must_be_bound_to_the_same_assertion(self, questions, change):
        q = questions["ST-05"]
        ref = _path(q, 2) + ":3"
        claim = _claim(q, 2, ref)
        answer = _answer(claim)
        if change == "split":
            answer["body"] = answer["body"].replace("初期値は", "初期値。別の値は")
        elif change == "negate":
            answer["body"] = claim["text"] + "ではない。"
        elif change == "wrong_line":
            claim["evidence_refs"] = [_path(q, 2) + ":30"]
        elif change == "inferred":
            claim["status"] = "inferred"
        elif change == "unverified":
            answer["citations"] = {"marks": [{"source": "claim", "claim_index": 0, "ref": ref,
                                              "doc": _path(q, 2), "state": "found_only", "loc": "3"}]}
        else:
            claim["evidence_refs"] = [ref.rsplit("/", 1)[1]]
        assert score.score_answer(q, answer)["supported"] == 0

    @pytest.mark.parametrize("separator", ["。", "｡"])
    def test_inline_citations_stay_with_their_sentence(self, questions, separator):
        q = questions["SF-01"]
        first, second = [c["text"] for c in q["gold"]["claims"]]
        ref = _path(q, 0)
        row = score.score_answer(q, {"body": f"{first}{separator}{second} `{ref}:13`。"})
        assert [c["matched_group"] for c in row["claims"]] == [None, ["e1"]]

    @pytest.mark.parametrize(("qid", "i", "source", "role"), [
        ("ST-05", 2, 3, "other_generation"), ("SF-08", 0, 2, "superseded")])
    def test_excluded_evidence_is_reported_separately(self, questions, qid, i, source, role):
        q = questions[qid]
        row = score.score_answer(q, _answer(_claim(q, i, _path(q, source) + ":3")))
        assert row["excluded"][role] and row["supported"] == 0

    def test_unknown_in_scope_is_not_proof_that_the_scope_was_searched(self, questions):
        q = questions["SF-05"]
        missing = {**_claim(q, 1), "status": "unknown", "reason_code": "not_found_in_scope"}
        answer = _answer(_claim(q, 0, _path(q, 0) + ":4"), missing)
        row = score.score_answer(q, answer)
        assert row["answerability"] == "partial" and row["supported"] == 1
        assert row["claims"][1]["absence"] == ["a1"] and row["claims"][1]["declared_unknown"]
        assert row["state"] == "review"
        missing["reason_code"] = "budget"
        assert not score.score_answer(q, answer)["claims"][1]["declared_unknown"]

    def test_matching_claims_do_not_override_opposite_verdict_or_extra_assertion(self, questions):
        q = questions["MM-09"]
        answer = _answer(_claim(q, 0, _path(q, 0) + ":段落11"), _claim(q, 1, _path(q, 1) + ":2-3"), extra="不一致")
        row = score.score_answer(q, answer)
        assert row["state"] == "review" and row["verdict"] == {"expected": "match", "matched": False}
        answer["body"] = answer["body"].removesuffix("不一致") + "一致。"
        assert score.score_answer(q, answer)["state"] == "matched"
        answer["body"] += "異常終了時は必ず再実行。"
        assert score.score_answer(q, answer)["state"] == "review"

    @pytest.mark.parametrize(("qid", "locations", "target", "contrast", "role"), [
        ("SF-03", [[(1, "3")], [(0, "3")]], 1, 0, "superseded"),
        ("IM-04", [[(2, "1-3")], [(0, "5-7"), (1, "5")], [(4, "3")]], 0, 2, "other_generation")])
    def test_comparison_evidence_cannot_be_reused_for_current_facts(self, questions, qid, locations, target, contrast, role):
        q = questions[qid]
        claims = [_claim(q, i, *[f"{_path(q, j)}:{loc}" for j, loc in group]) for i, group in enumerate(locations)]
        answer = _answer(*claims, extra=q["gold"]["conditions"][0]["text"])
        answer["sources"] = [{"doc_id": _path(q, j)} for group in locations for j, _ in group]
        row = score.score_answer(q, answer)
        assert row["supported"] == len(claims) and row["state"] == "matched"
        claims[target]["evidence_refs"].extend(claims[contrast]["evidence_refs"])
        row = score.score_answer(q, answer)
        assert row["excluded"][role] and row["state"] == "review"

    def test_repeated_comparison_source_must_keep_the_verified_location(self, questions):
        q = questions["SF-03"]
        old, current = _path(q, 1), _path(q, 0)
        answer = _answer(_claim(q, 0, old + ":3"), _claim(q, 1, current + ":3"), extra=q["gold"]["conditions"][0]["text"])
        marks = [{"source": "claim", "claim_index": i, "doc": doc, "loc": "3", "state": "doc_read"}
                 for i, doc in enumerate((old, current))]
        answer["citations"] = {"marks": marks}
        marks.append({"source": "block", "doc": old, "state": "doc_read"})
        assert score.score_answer(q, answer)["state"] == "matched"
        marks[-1]["loc"] = "3"
        assert score.score_answer(q, answer)["state"] == "matched"
        marks[-1]["loc"] = "99"
        row = score.score_answer(q, answer)
        assert row["state"] == "review" and row["excluded"]["superseded"] == ["e2"]

    def test_missing_completion_or_timeout_is_not_a_finished_answer(self, questions):
        q = questions["SF-01"]
        answer = _answer(_claim(q, 0, _path(q, 1) + ":3"), _claim(q, 1, _path(q, 0) + ":13"),
                         extra=q["gold"]["conditions"][0]["text"])
        answer["stop_kind"] = "timeout"
        assert score.score_answer(q, answer)["state"] == "review"
        del answer["completion"]
        assert score.score_answer(q, answer)["state"] == "review"
        del answer["stop_kind"]
        assert score.score_answer(q, answer)["state"] == "review"

    def test_public_history_name_only_disqualifies_reconstructed_claim_citations(self, questions):
        q = questions["SF-01"]
        ref = _path(q, 0) + ":13"
        answer = _answer(_claim(q, 0, ref), _claim(q, 1, ref), extra=q["gold"]["conditions"][0]["text"])
        answer["source_rows"] = [{"path": _path(q, 0), "positions": [], "group": "検索で見つかっただけ", "reason": "ファイル名"}]
        row = score.score_answer(q, answer)
        assert row["state"] == "review" and row["supported"] == 0 and row["unresolved"]
        answer["source_rows"] = [{"path": _path(q, 0), "positions": ["行13"], "group": "回答の根拠", "reason": ""}]
        assert score.score_answer(q, answer)["state"] == "matched"

    @pytest.mark.parametrize("public", [False, True])
    def test_cited_search_snippet_is_not_an_original_read(self, questions, public):
        q = questions["SF-01"]
        path = _path(q, 0)
        answer = _answer(_claim(q, 0, path + ":13"), _claim(q, 1, path + ":13"), extra=q["gold"]["conditions"][0]["text"])
        answer["sources"] = [{"doc_id": path}]
        marks = [{**m, "doc": path, "loc": "13"} for m in citation_marks.claim_marks(answer["data"]["claims"])]
        records = [{"rid": "t:1-1", "kind": "content", "doc": path, "tool": "es_search"}]
        answer["citations"] = citation_marks.build(marks, records, [])
        if public:
            answer = answer_shape.drop_internal_answer({"answer": answer})["answer"]
        row = score.score_answer(q, answer)
        assert row["state"] == "review" and row["supported"] == 0 and row["unresolved"]

    def test_impact_item_evidence_stays_with_the_claim_even_when_one_alternative_is_enough(self):
        q = score.load_questions("eval")["IM-09"]
        first = _claim(q, 0, "billing.cbl:12-14", "billing.cbl:26-29", "billing.cbl:34-35")
        second = _claim(q, 1, "schema.sql:25-26")
        answer = _answer(first, second, _claim(q, 2, "schema.sql:4", "schema.sql:28"),
                         extra="。".join(c["text"] for c in q["gold"]["conditions"]))
        row = score.score_answer(q, answer)
        assert row["items"]["supported"] == 3 and row["state"] == "matched"
        second["evidence_refs"].append(first["evidence_refs"].pop())
        row = score.score_answer(q, answer)
        assert row["supported"] == 3 and row["items"]["supported"] == 2 and row["state"] == "review"

    def test_conflicting_reconciliation_prevents_match(self, questions):
        q = questions["MM-09"]
        answer = _answer(_claim(q, 0, _path(q, 0) + ":段落11"), _claim(q, 1, _path(q, 1) + ":2-3"), extra="一致")
        comparison = {"item": "処理順", "verdict": "mismatch",
                      "spec": {"text": "引当後に確認", "doc_id": _path(q, 0), "loc": "段落11"},
                      "source": {"text": "確認後に引当", "doc_id": _path(q, 1), "loc": "2-3"}}
        answer["data"]["reconciliation"] = [comparison]
        row = score.score_answer(q, answer)
        assert row["state"] == "review" and not row["verdict"]["matched"]
        comparison["verdict"] = "match"
        comparison["source"]["text"] = "引当後に確認"
        assert score.score_answer(q, answer)["state"] == "matched"

    def test_single_saved_trial_distinguishes_stopped_missing_and_partial_answers(self, questions, tmp_path):
        q = questions["SF-01"]
        result = tmp_path / "result.json"
        result.write_text(json.dumps({"id": q["id"], "style": "json", "status": "ok"}), encoding="utf-8")
        saved = tmp_path / "answer.json"
        answer = _answer(_claim(q, 0, _path(q, 1) + ":3"), _claim(q, 1, _path(q, 0) + ":13"),
                         extra=q["gold"]["conditions"][0]["text"])
        for completion, state in (("stopped", "unavailable"), ("partial", "review"), ("complete", "matched")):
            saved.write_text(json.dumps({**answer, "completion": completion}), encoding="utf-8")
            row, = score.score_saved(saved)["rows"]
            assert row["state"] == state and row["style"] == "json"
        saved.write_text(json.dumps({"completion": "complete"}), encoding="utf-8")
        assert score.score_saved(saved)["rows"][0]["state"] == "missing"

    def test_ledger_uses_effective_trial_and_omits_answer_text(self, questions, tmp_path, capsys):
        q = questions["SF-01"]
        base = tmp_path / "trials" / "json" / "self" / q["id"]
        for attempt, status in enumerate(("failed", "ok", "failed"), 1):
            target = base if attempt == 1 else base / "retries" / str(attempt)
            target.mkdir(parents=True)
            (target / "result.json").write_text(json.dumps({"id": q["id"], "status": status}), encoding="utf-8")
            if status == "ok":
                answer = _answer(_claim(q, 0, _path(q, 1) + ":3"), extra="本文は出力しない")
                (target / "answer.json").write_text(json.dumps(answer), encoding="utf-8")
        assert score.main([str(tmp_path)]) == 0
        text = capsys.readouterr().out
        assert "本文は出力しない" not in text and "TAX-CPY" not in text
        row, = json.loads(text)["rows"]
        assert row["attempt"] == 2 and row["supported"] == 1
