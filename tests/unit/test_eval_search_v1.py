"""検索の比べの評価セット（eval/search-v1）の問いと正解を、資料に照らして確かめる。

正解の資料が実在すること・種類ごとの問いの数・画像の中だけの語が資料の文字の層に無いことを固定する。
説明: eval/search-v1/README.md。
"""
from __future__ import annotations

import importlib.util
import sys
from collections import Counter
from pathlib import Path

import pytest

from _internal_data import PUBLIC

if PUBLIC:
    pytest.skip("公開版には内部評価用の資料と実行スクリプトを含めません", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str = "build_corpus"):
    spec = importlib.util.spec_from_file_location(f"search_v1_{name}", ROOT / "eval" / "search-v1" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bc = _load()
gen = _load("gen_fixtures")


def test_questions_match_the_corpus():
    questions = bc.load_questions()
    assert bc.verify(questions, bc.source_files()) == []
    assert Counter(q["kind"] for q in questions) == {"phrase": 16, "ident": 10, "long": 7, "image": 9, "shape": 6}


def test_image_term_found_in_a_text_layer_is_reported():
    files = bc.source_files()
    leaked = {"id": "X-01", "kind": "image", "question": "q", "grep": "KMBNITE",
              "gold": [{"path": "共通運用/エラー画面_夜間.png"}]}
    problems = bc.verify([leaked], files)
    assert len(problems) == 1 and "会員窓口/03_ソース/KMBNITE.jcl" in problems[0]


def test_generator_refuses_to_clear_a_folder_that_is_not_its_own(tmp_path):
    keep = tmp_path / "questions.jsonl"
    keep.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit):
        gen.build_all(tmp_path)
    assert keep.read_text(encoding="utf-8") == "x"
