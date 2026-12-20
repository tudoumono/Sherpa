"""保存済みの架空の申請一覧を、作成のやり直しなしで採点する。"""
from __future__ import annotations

import json

import pytest
from openpyxl import Workbook

from scripts.bench.author_score import main, score_workbook

EXPECTED = {
    "columns": {"id": "申請ID", "amount": "金額（円）", "condition": "承認", "evidence": "根拠"},
    "rows": [
        {"id": "001", "amount": 49999, "condition": "不要", "evidence": "手順書§1"},
        {"id": "002", "amount": 50000, "condition": "必要", "evidence": "手順書§2"},
        {"id": "003", "amount": 50001, "condition": "必要", "evidence": "手順書§2"},
    ],
}


def _save(tmp_path, changes=None):
    book = Workbook()
    book.active.append(["表紙"])
    sheet = book.create_sheet("一覧")
    sheet.append(["申請の集計"])
    sheet.append(["根拠", "申請ID", "金額（円）", "承認"])
    sheet.append(["手順書§2", "003", 50001, "必要"])
    sheet.append(["手順書§1", "001", 49999, "不要"])
    sheet.append(["手順書§2", "002", 50000, "必要"])
    for addr, value in (changes or {}).items():
        sheet[addr].value = value
    sheet["B4"].number_format = "000"
    path = tmp_path / "out.xlsx"
    book.save(path)
    return path


def test_cli_scores_any_sheet_without_changing_it(tmp_path, capsys):
    path = _save(tmp_path)
    data = path.read_bytes()
    spec = tmp_path / "expected.json"
    spec.write_text(json.dumps({"columns": {"id": "申請ID", "amount": "金額（円）"},
                                "rows": [{"id": "001", "amount": 49999}, {"id": "002", "amount": 50000},
                                         {"id": "003", "amount": 50001}]}), encoding="utf-8")
    assert main([str(path), str(spec)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "passed" and result["timed_out"] is None
    assert (result["count"], result["total"]) == (3, 150000)
    assert path.read_bytes() == data
    assert score_workbook(path, EXPECTED)["status"] == "passed"


@pytest.mark.parametrize("changes,issue", [
    ({"B4": 1}, "id"),
    ({"B4": "003"}, "duplicate_id"),
    ({"C5": "50000"}, "amount_type"),
    ({"C5": True}, "amount_type"),
    ({"A5": None, "B5": None, "C5": None, "D5": None}, "count"),
    ({"C3": 50000}, "total"),
    ({"C3": 49999, "C4": 50001}, "amount"),
    ({"D5": "不要"}, "condition"),
    ({"A4": "手順書§2", "A5": "手順書§1"}, "evidence"),
    ({"A5": None}, "evidence"),
    ({"A2": "備考"}, "header"),
])
def test_details_must_match_by_id(tmp_path, changes, issue):
    result = score_workbook(_save(tmp_path, changes), EXPECTED)
    assert result["status"] == "insufficient"
    assert issue in result["issues"]


def test_formula_is_not_recalculated_or_counted_as_zero(tmp_path):
    path = _save(tmp_path, {"C5": "='[other.xlsx]Sheet'!A1"})
    result = score_workbook(path, EXPECTED)
    assert result["status"] == "needs_review"
    assert result["count"] == 3 and result["total"] is None
    assert "formula" in result["issues"] and "other.xlsx" not in json.dumps(result)


@pytest.mark.parametrize("count,total,status", [
    (3, 150000, "passed"),
    (2, 150000, "insufficient"),
    (3, 149999, "insufficient"),
    (3, "=SUM(C3:C5)", "needs_review"),
])
def test_summary_uses_detail_values_without_counting_itself(tmp_path, count, total, status):
    path = _save(tmp_path, {"B6": "件数", "C6": count, "B7": "合計", "C7": total})
    result = score_workbook(path, EXPECTED)
    assert result["status"] == status
    assert (result["count"], result["total"]) == (3, 150000)


def test_blank_workbook_fails_existing_validation(tmp_path):
    path = tmp_path / "blank.xlsx"
    Workbook().save(path)
    result = score_workbook(path, EXPECTED)
    assert result["status"] == "insufficient"
    assert "invalid_workbook" in result["issues"]


@pytest.mark.parametrize("turn,timed_out", [
    ({"status": "timeout"}, True),
    ({"status": "answer", "stop_sent": True}, True),
    ({"agentic_failure": "timeout"}, True),
    ({"status": "answer", "metrics": {"stop_kind": "timeout"}}, True),
    ({"limits": {"wall_clock_hit": True}}, True),
    ({"stop_kind": "completed"}, False),
    ({"completion": "partial", "limits": {"total_budget_hit": True}}, None),
    ({"status": "stopped", "body": "timeout"}, None),
    (None, None),
])
def test_timeout_requires_explicit_record_even_without_output(tmp_path, turn, timed_out):
    result = score_workbook(tmp_path / "absent.xlsx", EXPECTED, turn=turn)
    assert result["timed_out"] is timed_out
    assert result["status"] == ("timeout" if timed_out else "not_created")
    assert result["count"] is None and result["total"] is None


def test_timeout_keeps_artifact_result_but_fails_cli(tmp_path, capsys):
    path = _save(tmp_path)
    spec, turn = tmp_path / "spec.json", tmp_path / "turn.json"
    spec.write_text(json.dumps(EXPECTED), encoding="utf-8")
    turn.write_text('{"stop_kind":"timeout"}', encoding="utf-8")
    assert main([str(path), str(spec), "--turn", str(turn)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "timeout" and result["artifact_status"] == "passed"
