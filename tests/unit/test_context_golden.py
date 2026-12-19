"""`doc_context.assemble.build` の出力の回帰試験（文脈の中間の形を部品へ分ける前後で、保存する形の全文が 1 字も変わらないことの網）。

実物（`fixtures/` の原本）と合成（コードで組んだ Evidence IR）のケースごとに、`to_json_str` の全文の SHA-256・件数を
期待値（`tests/unit/goldens/context/`）と突き合わせる。あわせて保存と読み戻し（gzip・分割・鍵の照合）を確かめる。
期待値の作り直しは `scripts/golden/context_golden.py --write`、違いの中身は `scripts/golden/context_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import dataclasses
import gzip
import json

import pytest

from _internal_data import exported_cases

import _context_golden as cg


def _check(name: str, expected: dict) -> None:
    got = cg.snapshot(cg.case_text(name))
    if got == expected:
        return
    pytest.fail(f"{name}: Context IR が期待値と違う（scripts/golden/context_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(cg.diff_rows(expected, got)))


def test_every_case_has_a_golden():
    for path, names in ((cg.FIXTURE_GOLDEN, cg.fixture_cases()), (cg.SYNTHETIC_GOLDEN, cg.synthetic_cases())):
        expected = cg.read_golden(path)
        missing = [n for n in names if n not in expected]
        stale = sorted(n for n in exported_cases(expected) if n not in names)
        assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/context_golden.py --write）"


@pytest.mark.parametrize("name", cg.synthetic_cases())
def test_synthetic_context_matches_golden(name):
    _check(name, cg.read_golden(cg.SYNTHETIC_GOLDEN)[name])


@pytest.mark.slow
@pytest.mark.parametrize("rel", cg.fixture_cases())
def test_fixture_context_matches_golden(rel):
    _check(rel, cg.read_golden(cg.FIXTURE_GOLDEN)[rel])


@pytest.mark.parametrize("name", cg.synthetic_cases())
def test_saved_context_reads_back_the_same_text(tmp_path, name):
    from sherpa.ingest.doc_context import storage, core, id_mentions
    context, ir, source_name = cg.build_case(name)
    text = storage.to_json_str(context, ir)
    target = storage.write_json_atomic(tmp_path / "a.context.json", context, ir)
    assert target.read_bytes() == storage.to_gzip_bytes(context, ir)
    assert gzip.decompress(target.read_bytes()).decode("utf-8") == text
    loaded = storage.load_current(target, ir, source_name=source_name)
    assert loaded == context
    assert storage.to_json_str(loaded, ir) == text


def test_split_parts_join_into_one_document():
    """512 件ごとに分けて書いた全文が、分けずに書いた JSON と同じ。"""
    from sherpa.ingest.doc_context import storage, core, id_mentions
    context, ir, _source_name = cg.build_case("xlsx_many_rows")
    assert min(len(context.records), len(context.related_records), len(context.element_identifier_mentions)) > 512
    text = storage.to_json_str(context, ir)
    whole = {"key": json.loads(text)["key"], "context": dataclasses.asdict(context)}
    assert text == json.dumps(whole, ensure_ascii=False, separators=(",", ":")) + "\n"


def _other_hash(ir):
    return dataclasses.replace(ir, source=dataclasses.replace(ir.source, content_hash="sha256:" + "0" * 64))


def _other_value(ir):
    first = ir.elements[0]
    return dataclasses.replace(ir, elements=[dataclasses.replace(first, value="別の値"), *ir.elements[1:]])


@pytest.mark.parametrize("change", ["schema", "analyzer", "identifier_rules", "source_name", "source_hash", "value"])
def test_saved_context_is_not_read_back_when_the_key_differs(tmp_path, monkeypatch, change):
    from sherpa.ingest.doc_context import storage, core, id_mentions
    context, ir, source_name = cg.build_case("xls_row_labels")
    target = storage.write_json_atomic(tmp_path / "a.context.json", context, ir)
    if change == "schema":
        monkeypatch.setattr(core, "CONTEXT_IR_SCHEMA_VERSION", "context-ir-other")
    elif change == "analyzer":
        monkeypatch.setattr(core, "CONTEXT_ANALYZER_VERSION", "xlsx-context-rules-other")
    elif change == "identifier_rules":
        monkeypatch.setattr(core, "IDENTIFIER_ROLE_ANALYZER_VERSION", "identifier-role-rules-other")
    elif change == "source_name":
        source_name = "別の名前.xls"
    elif change == "source_hash":
        ir = _other_hash(ir)
    else:
        ir = _other_value(ir)
    assert storage.load_current(target, ir, source_name=source_name) is None


def test_broken_saved_context_is_not_read_back(tmp_path):
    from sherpa.ingest.doc_context import storage, core, id_mentions
    context, ir, source_name = cg.build_case("ppt_title")
    target = tmp_path / "a.context.json"
    assert storage.load_current(target, ir, source_name=source_name) is None
    payload = json.loads(storage.to_json_str(context, ir))
    del payload["context"]["regions"][0]["region_id"]
    target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert storage.load_current(target, ir, source_name=source_name) is None


def test_values_that_are_not_json_are_refused():
    from sherpa.ingest.doc_context import storage, core, id_mentions
    context, ir, _source_name = cg.build_case("pdf_page")
    with pytest.raises(TypeError, match="not JSON serializable"):
        storage.to_json_str(dataclasses.replace(context, document_titles={"page:1": object()}), ir)


def test_identifier_mentions_keep_the_bound_and_the_range():
    from sherpa.ingest.doc_context import storage, core, id_mentions
    locator = {"part": "body"}
    text = " ".join(f"K{index:02d}" for index in range(10))
    batch = id_mentions.identifier_mentions_with_metadata(text, field_label="", evidence_id="e", locator=locator,
                                                         max_mentions=4)
    assert (len(batch.mentions), batch.mention_count, batch.overflow_count, batch.complete) == (4, 10, 6, False)
    ranged = id_mentions.identifier_mentions_with_metadata(text, field_label="", evidence_id="e", locator=locator,
                                                          match_start=4, match_end=12)
    assert [m.value for m in ranged.mentions] == ["K01", "K02"] and ranged.complete
    with pytest.raises(ValueError, match="max_mentions"):
        id_mentions.identifier_mentions_with_metadata(text, field_label="", evidence_id="e", locator=locator,
                                                     max_mentions=-1)
