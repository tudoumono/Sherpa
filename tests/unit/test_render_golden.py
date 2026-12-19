"""`rag_render.api.render` の出力の回帰試験（描画を部品へ分ける前後で rag.md と chunk が 1 字も変わらないことの網）。

実物（`fixtures/` の原本）と合成（コードで組んだ Evidence IR）のケースごとに、Markdown と chunk の列の SHA-256・件数を
期待値（`tests/unit/goldens/render/`）と突き合わせる。期待値の作り直しは `scripts/golden/render_golden.py --write`、
違いの中身は `scripts/golden/render_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import copy
import dataclasses
import gzip

import pytest

from _internal_data import exported_cases, linux_pdf_snapshot

import _render_golden as rg


def _check(name: str, expected: dict) -> None:
    got = rg.snapshot(rg.render_case(name))
    if got == expected or got == linux_pdf_snapshot(expected):
        return
    pytest.fail(f"{name}: 描画が期待値と違う（scripts/golden/render_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(rg.diff_rows(expected, got)))


def test_every_case_has_a_golden():
    for path, names in ((rg.FIXTURE_GOLDEN, rg.fixture_cases()), (rg.SYNTHETIC_GOLDEN, rg.synthetic_cases())):
        expected = rg.read_golden(path)
        missing = [n for n in names if n not in expected]
        stale = sorted(n for n in exported_cases(expected) if n not in names)
        assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/render_golden.py --write）"


@pytest.mark.parametrize("name", rg.synthetic_cases())
def test_synthetic_render_matches_golden(name):
    _check(name, rg.read_golden(rg.SYNTHETIC_GOLDEN)[name])


@pytest.mark.slow
@pytest.mark.parametrize("rel", rg.fixture_cases())
def test_fixture_render_matches_golden(rel):
    _check(rel, rg.read_golden(rg.FIXTURE_GOLDEN)[rel])


@pytest.mark.parametrize("name", rg.synthetic_cases())
def test_given_context_renders_the_same_and_validates(name):
    from sherpa.ingest.rag_render import api; from sherpa.ingest.doc_context import assemble
    kwargs = rg.case_input(name)
    ir = kwargs.pop("ir")
    built = api.render(ir, **kwargs)
    given = api.render(ir, context=assemble.build(ir, source_name=kwargs["source_name"]), **kwargs)
    assert rg.snapshot(given) == rg.snapshot(built)
    assert given.context == built.context
    assert api.validation_errors(ir, built) == []


def test_chunk_writers_write_the_same_lines(tmp_path):
    from sherpa.ingest.rag_render import api
    chunks = rg.render_case("docx_objects").chunks
    expected = "".join(line + "\n" for line in rg.chunk_lines(chunks))
    written = api.write_chunks_atomic(tmp_path / "a.rag_chunks.jsonl", chunks)
    assert gzip.decompress(written.read_bytes()).decode("utf-8") == expected
    assert gzip.decompress(api.chunks_gzip_bytes(chunks)).decode("utf-8") == expected


def test_validation_errors_name_each_broken_contract():
    from sherpa.ingest.rag_render import api
    kwargs = rg.case_input("docx_objects")
    ir = kwargs.pop("ir")
    result = api.render(ir, **kwargs)
    chunks = copy.deepcopy(result.chunks)
    split = next(c for c in chunks if c["field_group_count"] > 1)
    singles = [c for c in chunks if c["field_group_count"] == 1]
    singles[0].update({"citations": []})
    singles[1].update({"citations": [{"evidence_id": "evidence:none"}], "source_rel_path": "",
                       "relations": [{"source_id": "evidence:none", "target_id": "evidence:none"}]})
    singles[2].update({"evidence_tier": "derived", "coverage_statuses": None, "has_unresolved_coverage": None,
                       "needs_optional_vision": None})
    chunks.remove(split)
    notice_ir = dataclasses.replace(ir, coverage=[*ir.coverage, dataclasses.replace(
        ir.coverage[0], coverage_id="coverage:extra", status="failed", content_basis="structured")])
    tampered = dataclasses.replace(result, chunks=chunks, markdown=result.markdown + "| 表 |\n")
    kinds = sorted({error.split(":")[0] for error in api.validation_errors(notice_ir, tampered)})
    assert kinds == [
        "canonical_tier_missing", "citation_missing", "coverage_notice_missing",
        "coverage_statuses_missing", "element_coverage_missing", "field_group_incomplete", "generated_pipe_table",
        "rag_md_anchor_mismatch", "relation_endpoint", "sibling_mismatch", "source_rel_path_missing",
        "unknown_evidence", "unresolved_flag_missing", "vision_flag_missing",
    ]


def test_render_refuses_invalid_inputs():
    from sherpa.ingest import ai_observation; from sherpa.ingest.rag_render import api
    kwargs = rg.case_input("ai_observation")
    ir = kwargs.pop("ir")
    with pytest.raises(ValueError, match="invalid Evidence IR"):
        api.render(dataclasses.replace(ir, schema_version="old"), source_name="a.docx")
    capped = dataclasses.replace(ir, coverage=[dataclasses.replace(
        item, status="unsupported", reason_code="scan_cap_reached") if index == 0 else item
        for index, item in enumerate(ir.coverage)])
    with pytest.raises(ValueError, match="incomplete source scan"):
        api.render(capped, source_name="a.docx")
    other = rg.case_input("figure_texts")["ir"]
    with pytest.raises(ValueError, match="invalid AI Observation Set"):
        api.render(other, source_name="a.docx", observation_set=kwargs["observation_set"])
    assert isinstance(kwargs["observation_set"], ai_observation.AIObservationSet)
