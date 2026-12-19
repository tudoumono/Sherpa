"""質問から回答までの評価（eval/biz-v1）の資料・問い・事象の台帳を固定する。

正解の資料と箇所が実在すること・画像の中だけの語が文字の層に無いこと・資料が生成の台本と一致することを確かめる。
説明: eval/biz-v1/README.md。
"""
from __future__ import annotations

import copy
import importlib.util
import sys
from collections import Counter
from pathlib import Path

import pytest

from _internal_data import PUBLIC

if PUBLIC:
    pytest.skip("公開版には内部評価用の資料と実行スクリプトを含めません", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"biz_v1_{name}", ROOT / "eval" / "biz-v1" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


chk = _load("check")
gen = chk.gen


def test_questions_and_events_match_the_corpus():
    questions = chk.load_questions()
    assert chk.verify(questions, chk.load_events(), chk.corpus_files()) == []
    assert Counter(q["kind"] for q in questions) == {"impact": 4, "explain": 5, "screen": 4, "error": 3, "report": 3,
                                                     "abolished": 5, "dataflow": 3, "mismatch": 4, "list": 5}


def test_checker_reports_leaks_and_wrong_locations():
    files = chk.corpus_files()
    q = copy.deepcopy(next(x for x in chk.load_questions() if x["id"] == "MM-01"))
    q["gold"][1]["at"]["lines"] = [1, 1]
    q["absent"] = [{"under": "貸出管理/06_ソース", "term": "RNT0150"}]
    problems = chk.verify([q], [], files)
    assert any("IF WK-ENTAI-NISSU >= 21" in p for p in problems)
    assert any("RNT150.cbl" in p and "無いはずの RNT0150" in p for p in problems)
    active = copy.deepcopy(next(x for x in chk.load_questions() if x["id"] == "AB-04"))
    active["gold"][0]["at"]["row"] = 5
    assert any("図形の無いはずの行 5" in p for p in chk.verify([active], [], files))
    leaks = chk.image_only_leaks(files, ["RNTJ010"])
    assert len(leaks) == 1 and "貸出管理/06_ソース/jcl/RNTJ010.jcl" in leaks[0]


@pytest.mark.skipif(not any(Path(f).exists() for f in gen.sv1.FONTS), reason="日本語のフォントが無い")
def test_corpus_is_what_the_generator_makes(tmp_path):
    gen.build_all(tmp_path)
    made, kept = chk.corpus_files(tmp_path), chk.corpus_files()
    assert sorted(made) == sorted(kept)
    for rel in kept:
        assert chk._layers.text_layer(made[rel]) == chk._layers.text_layer(kept[rel]), rel


def test_generator_refuses_to_clear_a_folder_that_is_not_its_own(tmp_path):
    keep = tmp_path / "questions.jsonl"
    keep.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit):
        gen.build_all(tmp_path)
    assert keep.read_text(encoding="utf-8") == "x"
