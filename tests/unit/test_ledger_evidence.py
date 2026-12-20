"""保存済みの調査記録で、検索・原本・計画書・回答の到達を分ける。"""
from __future__ import annotations

import json

import pytest

from scripts.bench import ledger_evidence as evidence, ledger_eval

pytestmark = pytest.mark.unit

SOURCE = "現行/src/処理.cbl"
SPEC = "現行/設計.xlsx"
RULE = "現行/規程.pdf"
INCIDENT = "現行/報告.md"


def _calls(*rows):
    return {"v": 1, "calls": len(rows), "missing": 0, "route": list(rows), "found": []}


def _step(tool, path, position, status="ok"):
    return {"tool": tool, "status": status, "docs": [{"doc": path, "range": position}]}


def test_replay_trial_compares_all_four_kinds_without_promoting_snippets(tmp_path, capsys):
    expected = {"incident": [INCIDENT + ":5"], "regulation": [RULE + ":2ページ"],
                "source": [SOURCE + ":7-9"], "spec_doc": [SPEC + ":項目!A1:B3"]}
    ledger_eval.dump(tmp_path / "expected.json", expected)
    ledger_eval.dump(tmp_path / "result.json", {"classification": {"class": "complete", "reason": "complete"}})
    ledger_eval.dump(tmp_path / "calls.json", _calls(
        _step("ripgrep_search", SOURCE, "7"), _step("read_doc", SOURCE, "3-7"),
        _step("read_doc", SOURCE, "8-13"), _step("xlsx_range", SPEC, "項目!A1:B3"),
        _step("pdf_pages", RULE, "ページ 1-5"), _step("es_search", INCIDENT, "5")))
    ledger_eval.dump(tmp_path / "answer.json", {
        "completion": "complete", "body": f"実装は `{SOURCE}:7-9`。報告は `{INCIDENT}:5`。設計は `{SPEC}:項目!A1:B3`。",
        "data": {"claims": [{"evidence_refs": [SPEC + ":項目!A1:B3"]}]},
        "source_rows": [
            {"path": SPEC, "group": "回答の根拠", "positions": ["項目!A1:B3"]},
            {"path": RULE, "group": "その他の参考資料", "positions": ["2 ページ"]},
            {"path": INCIDENT, "group": "回答の根拠", "positions": ["行5"], "reason": "検索結果に本文の一部"}]})
    (tmp_path / "plan.md").write_text(f"""## 母集団
- [x] a · 処理 · 計算 · 要: source, spec_doc
    - source: {SOURCE}:7-10
    - spec_doc: {SPEC}:項目!A1:B3
- [ ] b · 規程 · 条件 · 要: spec_doc
    - spec_doc: {RULE}:2ページ
- [x] c · 報告 · 例外 · 要: spec_doc
    - spec_doc: {INCIDENT}:5
""", encoding="utf-8")
    assert evidence.main([str(tmp_path), str(tmp_path / "expected.json")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["end_state"]["completed"] is True
    source, spec, rule, incident = out["rows"]
    assert source == {"kind": "source", "ref": SOURCE + ":7-9", "found": "確認済み",
                      "read": "確認済み", "checked": "確認済み", "cited": "確認済み"}
    assert spec["found"] == "未確認" and spec["read"] == spec["checked"] == spec["cited"] == "確認済み"
    assert rule["read"] == "確認済み" and rule["checked"] == rule["cited"] == "未確認"
    assert incident["found"] == incident["checked"] == incident["cited"] == "確認済み"
    assert incident["read"] == "未確認" and out["by_kind"]["incident"] == "未確認"


def test_wrong_generation_wrong_line_and_auto_added_source_are_not_confirmation():
    old = "旧/src/処理.cbl"
    calls = _calls(_step("es_search", old, "9"), _step("read_doc", old, "8-10"),
                   _step("read_around", SOURCE, "8-9"), _step("read_doc", SOURCE, "10", "error"))
    answer = {"body": f"参照 `処理.cbl:8-10`、`{SOURCE}`。", "sources": [{"doc_id": SOURCE}],
              "referenced_docs": [{"path": SOURCE, "ranges": [[8, 9]]}],
              "data": {"claims": [{"evidence_refs": [old + ":8-10", SOURCE + ":7"]}]}}
    plan = f"## 母集団\n- [x] a · 処理 · 対象 · 要: source\n    - source: {SOURCE}:8-9; {old}:8-10"
    row, = evidence.compare({"source": [SOURCE + ":8-10"]}, calls, answer, plan)["rows"]
    assert {row[k] for k in ("found", "read", "checked", "cited")} == {"未確認"}


def test_explicit_empty_missing_and_unfinished_are_different(tmp_path):
    ledger_eval.dump(tmp_path / "calls.json", {"absent": "no_record"})
    expected = {"source": [SOURCE + ":3"], "regulation": []}
    out = evidence.replay(tmp_path, expected)
    assert out["by_kind"] == {"source": "欠測", "spec_doc": "欠測", "regulation": "該当なし", "incident": "欠測"}
    assert {out["rows"][0][k] for k in ("found", "read", "checked", "cited")} == {"欠測"}
    for mark, detail in [("-", "無い: 見つからない"), ("x", f"spec_doc: {SOURCE}:3")]:
        plan = f"## 母集団\n- [{mark}] a · 処理 · 確認 · 要: source\n    - {detail}"
        assert evidence.compare(expected, None, None, plan)["rows"][0]["checked"] == "未確認"


def test_trace_turn_does_not_borrow_other_turns_or_count_requested_ranges(tmp_path):
    log = tmp_path / "trace.jsonl"
    records = [{"kind": "meta", "mask": False},
               {"kind": "turn", "answer_id": 4, "calls": {"calls": 1, "missing": 0},
                "route": [_step("read_doc", SOURCE, "7-10")]},
               {"kind": "turn", "answer_id": 6, "calls": {"calls": 3, "missing": 1},
                "route": [_step("ripgrep_search", SOURCE, "8"), _step("read_doc", SOURCE, "8-9", "truncated"),
                          _step("pdf_pages", RULE, "ページ 1-5")],
                "referenced_docs": [{"path": SOURCE, "ranges": [[8, 9]]}]},
               {"kind": "turn", "answer_id": 7, "calls": {"calls": 1, "missing": 0},
                "tool_marks": {"source": "calls", "outer_clipped": 1}, "route": [_step("read_doc", SOURCE, "7-10")]},
               {"kind": "conversation", "conv": 1}]
    log.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    expected = {"source": [SOURCE + ":8"], "regulation": [RULE + ":2ページ"]}
    with pytest.raises(ValueError):
        evidence.replay(log, expected)
    first = evidence.replay(log, expected, answer_id=4)
    assert first["rows"][0]["read"] == "確認済み"
    src, rule = evidence.replay(log, expected, answer_id=6)["rows"]
    assert src["found"] == "確認済み" and src["read"] == src["checked"] == src["cited"] == "欠測"
    assert rule["read"] == rule["found"] == "欠測"
    assert evidence.replay(log, expected, answer_id=7)["rows"][0]["read"] == "欠測"


def test_read_around_uses_the_recorded_lines_without_counting_grep_or_requested_window():
    calls = _calls(_step("read_around", SOURCE, "9 行目の前後 3 行"))
    answer = {"source_rows": [{"path": SOURCE, "group": "回答の根拠", "positions": ["行8-10"]}]}
    expected = {"source": [SOURCE + ":8", SOURCE + ":11"]}
    inside, outside = evidence.compare(expected, calls, answer, None)["rows"]
    assert inside["read"] == "確認済み" and outside["read"] == "未確認"
    es = _calls(*calls["route"], _step("es_search", SOURCE, "8"))
    assert evidence.compare(expected, es, answer, None)["rows"][0]["read"] == "確認済み"
    calls = _calls(*calls["route"], _step("ripgrep_search", SOURCE, "8"))
    assert evidence.compare(expected, calls, answer, None)["rows"][0]["read"] == "欠測"


def test_invalid_line_list_is_not_partially_counted_as_confirmation():
    with pytest.raises(ValueError):
        evidence.compare({"source": [SOURCE + ":8,10-9"]}, None, None, None)


def test_source_is_not_replaced_by_a_verified_design_record():
    plan = f"## 母集団\n- [x] b · 仕様 · 対象 · 要: spec_doc\n    - spec_doc: {RULE}:2ページ"
    calls = _calls(_step("pdf_page_ocr", RULE, "ページ 2 の OCR"))
    answer = {"body": f"`{RULE}:2ページ`", "source_rows": [
        {"path": RULE, "group": "回答の根拠", "positions": ["2 ページ"]}]}
    out = evidence.compare({"source": [SOURCE + ":12"], "spec_doc": [RULE + ":2ページ"]}, calls, answer, plan)
    assert out["by_kind"]["spec_doc"] == "確認済み"
    assert out["by_kind"]["source"] == "未確認"


@pytest.mark.parametrize("body,state", [(None, "欠測"), ("記載なし", "未確認")])
def test_hidden_claims_do_not_prove_visible_citations(body, state):
    answer = {"body": body, "data": {"claims": [{"status": "unknown", "evidence_refs": [SOURCE + ":7"]}]}}
    row = evidence.compare({"source": [SOURCE + ":7"]}, None, answer, None)["rows"][0]
    assert row["cited"] == state


def test_only_visible_reconciliation_rows_supply_citations():
    match = {"item": "処理", "verdict": "match", "source": {"doc_id": SOURCE, "line": 7, "line_end": 9}}
    hidden = {"item": "", "verdict": "match", "source": {"doc_id": SOURCE, "loc": "11"}}
    answer = {"body": "照合済み", "data": {"reconciliation": [match, hidden]}}
    results = evidence.compare({"source": [SOURCE + ":7-9", SOURCE + ":11"]}, None, answer, None)
    assert [r["cited"] for r in results["rows"]] == ["確認済み", "未確認"]


@pytest.mark.parametrize("want, state", [("表!A2:B3", "確認済み"), ("表!B3", "確認済み"),
                                        ("別表!A2:B3", "未確認"), ("表!A2:F3", "未確認")])
def test_read_range_must_cover_all_expected_cells_on_same_sheet(want, state):
    calls = _calls(_step("xlsx_range", SPEC, "表!A1:E50"))
    answer = {"source_rows": [{"path": SPEC, "group": "回答の根拠", "positions": ["表!A1:E50"]}]}
    row = evidence.compare({"spec_doc": [SPEC + ":" + want]}, calls, answer, None)["rows"][0]
    assert row["read"] == state
