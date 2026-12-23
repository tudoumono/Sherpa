"""更新分岐の試験で共有する仮の資料フォルダと外部接続の差し替え。"""
from __future__ import annotations

import contextlib

import openpyxl
import pytest

from sherpa import corpus_docs, store, text_encoding, worlds
from sherpa.es import build, base, freshness, missing_vectors
from sherpa.ingest import world_neo4j
from sherpa.ingest.runs import graph_reflect, full_run, change_sync
from sherpa.ingest.derived import publish
from tests._replace_row import use_offline_rows, offline_row


@pytest.fixture(autouse=True)
def _offline_rows(monkeypatch):
    use_offline_rows(monkeypatch)


@pytest.fixture(autouse=True)
def _ocr_on(monkeypatch):
    """OCR の既定は切。この file は OCR を入れた状態の挙動を見る。"""
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})


def _build_world(tmp_path):
    wd = tmp_path / "world"
    wd.mkdir()
    dmd = tmp_path / "derived"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "明細"
    ws["A1"], ws["B1"] = "No", "内容"
    ws["A2"], ws["B2"] = 1, "サンプル内容"
    wb.save(wd / "a.xlsx")
    rep = publish.build_derived(wd, dmd, row=offline_row("w"))
    assert rep["evidence_ir_failed"] == 0 and rep["rag_failed"] == 0
    return wd, dmd


def _bump_marker(dmd, name):
    marker = dmd / name
    marker.write_text(marker.read_text(encoding="utf-8") + ";simulated-version-bump", encoding="utf-8")


def _fake_es_meta_req(calls: list):
    # 外部境界（実 ES への通信）を遮断する。`index_world` を短絡しても bulk 成功後の
    # `confirm_human_md_meta` が GET→PUT で `_req` を呼ぶため、(method, path) を記録する。
    def _req(method, path, body=None, **kw):
        calls.append((method, path))
        return {"index": {"mappings": {}}} if path.endswith("/_mapping") else {}
    return _req


def _index_world_returns(monkeypatch, **result):
    monkeypatch.setattr(build, "index_world",
                        lambda world, content_sig=None, **kw: {"available": True, "indexed": 1, "chunks": 1, **result})


def _capture_finish(monkeypatch) -> list:
    finished: list[dict] = []
    monkeypatch.setattr(store, "finish_ingest_run",
                        lambda run_id, **kw: finished.append({"run_id": run_id, **kw}))
    return finished


def _flag_reasons(finished) -> list:
    return [f.get("reason") for f in finished[0]["extraction_snapshot"].get("flags", [])]


@pytest.fixture(name="_stub")
def _refresh_world(monkeypatch, tmp_path):
    """`_sync_impl()` を DB/Neo4j/ES 無しで駆動する。部品 `derived`/派生ファイルは実物のまま。"""
    wd, dmd = _build_world(tmp_path)
    calls: dict[str, list] = {"run": [], "world_state": [], "index_world": [], "needs_reindex": [], "reflect_graph": [],
                              "req": []}

    # Neo4j 反映（`_reflect_graph_after_rag_rewrite`）とグラフ修復（`check_graph_counts`）は実 Neo4j に
    # 触れるため差し替える（後者は整合済み None を返し、本ファイルの対象外の修復分岐を発火させない）。
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite",
                        lambda world, **_kw: calls["reflect_graph"].append(world))
    monkeypatch.setattr(world_neo4j, "check_graph_counts", lambda *a, **kw: None)

    monkeypatch.setattr(
        full_run, "world_state",
        lambda world, **kw: calls["world_state"].append(world) or ("sig", {}))
    settled_report = text_encoding.stamp_detect_version(corpus_docs.empty_scan_report())
    monkeypatch.setattr(store, "get_world",
                        lambda world: {"last_sig": "sig", "last_manifest": {}, "last_doc_count": 0,
                                       "last_scan_report": settled_report})
    monkeypatch.setattr(change_sync, "_derived_stale", lambda world: False)
    monkeypatch.setattr(worlds, "world_dir", lambda world: wd)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)

    @contextlib.contextmanager
    def _noop_lock(world_id):
        yield
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(change_sync.failed_docs, "note_missing_sidecars", lambda world, rels: None)
    monkeypatch.setattr(store, "update_ingest_run_snapshot", lambda run_id, snapshot: None)

    monkeypatch.setattr(base, "_req", _fake_es_meta_req(calls["req"]))

    def _index_world(world, content_sig=None, **kw):
        calls["index_world"].append(content_sig)
        return {"available": True, "indexed": 1, "chunks": 1}
    monkeypatch.setattr(build, "index_world", _index_world)

    def _needs_reindex(world, sig, **kw):
        calls["needs_reindex"].append(sig)
        return False
    monkeypatch.setattr(freshness, "needs_reindex", _needs_reindex)
    monkeypatch.setattr(missing_vectors, "fill_missing_vectors",
                        lambda world, settings=None, **kw: {"available": True, "filled": 0, "missing": 0})

    def _run(world, **kw):
        calls["run"].append({"reflect": kw.get("reflect", True)})
        return {"status": "auto_published", "ledger": 0, "flags": []}
    monkeypatch.setattr(full_run, "run", _run)
    monkeypatch.setattr(full_run, "_run_locked", _run)

    return {"calls": calls, "wd": wd, "dmd": dmd}


def _rag_md(stub) -> str:
    return (stub["dmd"].parent / "rag" / "a.xlsx.rag.md").read_text(encoding="utf-8")
