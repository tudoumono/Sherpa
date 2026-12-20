"""追加スキルの突合、図の入力制限、集計値の検証。"""
import runpy
from pathlib import Path

import pytest

_BASE = Path(__file__).resolve().parents[2] / "sherpa" / "skills_base"


def test_reconcile_keeps_duplicates_and_typed_values():
    compare = runpy.run_path(str(_BASE / "investigate-data-analysis/scripts/reconcile.py"))["compare"]
    left = [("01", 2), (1, 3), (1, 4), ("02", None), ("03", 0), (None, 9)]
    right = [("1", 3), ("01", 2), ("02", ""), ("03", False)]
    result = compare(left, right)
    assert result["rows"] == (6, 4)
    assert result["counts"] == {"一致": 1, "重複": 1, "右のみ": 1, "差異": 2, "キー欠落": 1}
    assert result["details"][1] == ("重複", [1, 2], [])


def test_diagram_only_builds_from_plain_labels():
    source = runpy.run_path(str(_BASE / "create-diagram/scripts/diagram.py"))["source"]
    for kind in ("dot", "sequence", "flow"):
        text = source(kind, ["受付", "記録"], [(0, 1, "登録", "推定")])
        assert "推定" in text and "受付" in text
        for label in ('x"] [image="a', "%%{init}%%", "x\nclick n1", "<img>", "file:///x", "http://x"):
            with pytest.raises(ValueError):
                source(kind, ["受付", label], [(0, 1, "登録", "推定")])


def test_chart_rejects_missing_or_misaligned_series():
    render = runpy.run_path(str(_BASE / "create-chart/scripts/chart.py"))["render"]
    for values in ([1], [2, float("nan")], [True, 0], [1, None]):
        with pytest.raises(ValueError):
            render("bar", ["朝", "夕"], {"受付": values}, title="日報", xlabel="時間帯",
                   ylabel="件数", note="全拠点", path="集計.png")
