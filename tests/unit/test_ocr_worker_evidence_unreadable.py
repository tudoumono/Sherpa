"""OCR ワーカーが公開中の証跡を読めないとき、差し替えの途中なら再試行の待ちに戻し、文書が消えていれば古い扱いで終えることを確かめる。

外部の境界（Postgres の仕事の表）だけを偽物にし、公開中の派生の木（世代の印・ir 層・証跡）は使い捨ての置き場に本物を置く。
"""
from __future__ import annotations

import pytest

from sherpa import store
from sherpa.ingest import derived_generation, evidence_ir, ocr_worker
from sherpa.ingest.derived import publish
from tests.unit.test_ocr_worker import SOURCE, FakeEngine, _patch_lease, _patch_runtime_worlds, _picture_route


@pytest.fixture
def setup(monkeypatch, tmp_path):
    """公開中の派生の木（世代の印と、仕事の文書の証跡）がそろった状態と、仕事を 1 回動かす関数・終え方の記録。"""
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {"ocr_enabled": True})
    ir, asset_root, _decision, job = _picture_route(tmp_path)
    derived = tmp_path / "canonical"
    derived_generation.active_dir(derived).mkdir(parents=True)
    (derived_generation.active_dir(derived) / publish._WORLD_SIG_MARKER).write_text("sig-1\n", encoding="utf-8")
    evidence = derived_generation.active_ir_dir(derived) / (job["source_rel_path"] + ".evidence.json")
    evidence.parent.mkdir(parents=True)
    evidence.write_text(evidence_ir.to_json_str(ir), encoding="utf-8")
    _patch_runtime_worlds(monkeypatch, tmp_path)
    _patch_lease(monkeypatch, job, cached=None)
    ended: list[tuple] = []
    monkeypatch.setattr(ocr_worker.ocr_jobs, "mark_stale", lambda *a, **kw: ended.append(("stale", kw)))
    monkeypatch.setattr(ocr_worker.ocr_jobs, "fail_job",
                        lambda *a, **kw: ended.append(("fail", kw)) or {**job, "status": "queued"})
    monkeypatch.setattr(ocr_worker.ocr_jobs, "put_cached_result_for_lease", lambda *a, **kw: {"result_payload": a[-1]})
    monkeypatch.setattr(ocr_worker.ocr_jobs, "complete_job", lambda *a, **kw: ended.append(("done", kw)) or {**job})
    _generation_is_current, job_is_current, load_ir, *_rest = ocr_worker._runtime_callbacks()

    def run():
        return ocr_worker.run_once("worker-1", engine=FakeEngine(), job_is_current=job_is_current, load_ir=load_ir,
                                   resolve_source=lambda leased: SOURCE, resolve_asset_root=lambda leased: asset_root)
    return derived, evidence, run, ended


def _move_the_tree_aside(derived, evidence):
    aside = derived.with_name("." + derived.name + ".rebind-bak")
    derived.rename(aside)
    return lambda: aside.rename(derived)


def _swap_the_document(derived, evidence):
    bak = evidence.with_name(evidence.name + publish._RECONVERT_BACKUP_SUFFIX)
    evidence.rename(bak)
    return lambda: bak.rename(evidence)


@pytest.mark.parametrize("swap", [_move_the_tree_aside, _swap_the_document])
def test_unreadable_evidence_during_a_swap_puts_the_job_back_to_retry_and_it_runs_once_readable(setup, swap):
    """付け替え（派生の木ごと退避）や 1 文書の差し替えの途中で公開中の証跡を読めない間は、仕事を古い扱いにせず再試行の待ちに戻す。
    読めるようになれば処理される。"""
    derived, evidence, run, ended = setup

    put_back = swap(derived, evidence)
    result = run()
    assert result.status == "failed"
    assert [e[0] for e in ended] == ["fail"] and ended[0][1]["retryable"] is True

    put_back()
    assert run().status == "succeeded"
    assert [e[0] for e in ended] == ["fail", "done"]


def test_a_job_whose_document_is_gone_from_the_settled_tree_ends_as_stale(setup):
    """公開中の派生の木がそろっていて差し替えの途中でもないのに証跡だけが無い（文書が消えた）仕事は、失敗にせず古い扱いで終える。"""
    _derived, evidence, run, ended = setup

    evidence.unlink()
    result = run()

    assert result.status == "stale"
    assert [e[0] for e in ended] == ["stale"]


def test_evidence_back_in_place_after_a_failed_read_puts_the_job_back_to_retry(setup, monkeypatch):
    """差し替えの窓で証跡を読めなかった直後に差し替えが終わり証跡が戻っていれば、古い扱いにせず再試行の待ちに戻す。"""
    _derived, _evidence, run, ended = setup
    real = ocr_worker.ocr_input.read_evidence_cached
    misses = iter([FileNotFoundError("差し替えの窓")])

    def read_once_missing(path):
        miss = next(misses, None)
        if miss is not None:
            raise miss
        return real(path)
    monkeypatch.setattr(ocr_worker.ocr_input, "read_evidence_cached", read_once_missing)

    result = run()

    assert result.status == "failed"
    assert [e[0] for e in ended] == ["fail"] and ended[0][1]["retryable"] is True
