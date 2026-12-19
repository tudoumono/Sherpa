"""差分保存の再現（eval/period-diff-v1）で、説明資料の約束のうち今の実装で守れているものが崩れないことを確かめる。

今の実装で約束どおりにならない項目（共通部品の版への呼び出し・設計書とソースの言及・点検に出ない置き方など）は
ここでは確かめない。項目の一覧と結果は `python3 eval/period-diff-v1/check.py` と
docs/reports/2026-12-16-差分保存の説明資料と実装の検証.md にある。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from _internal_data import PUBLIC

if PUBLIC:
    pytest.skip("公開版には内部評価用の資料と実行スクリプトを含めません", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("period_diff_v1_check", ROOT / "eval" / "period-diff-v1" / "check.py")
chk = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = chk
_spec.loader.exec_module(chk)

KEPT = {"G1", "G2", "G3", "G4", "G5", "G9", "G10", "G11", "G12", "G13", "G14", "L1", "L2", "L3", "L4", "L5", "L6",
        "B4", "B6", "B7", "B8", "B10", "B11", "B13", "B14", "E1"}


def test_kept_promises_still_hold():
    chk.RESULTS.clear()
    chk.graph_checks()
    chk.layout_checks()
    chk.effective_checks()
    got = {r.id: r for r in chk.RESULTS}
    broken = {i: got[i].actual for i in sorted(KEPT) if not got[i].ok}
    assert not broken, broken
