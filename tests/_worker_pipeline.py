"""全体取り込みの試験で共有する外部サービスの差し替え。"""
from __future__ import annotations

import contextlib

import pytest

from sherpa import corpus_docs, reconcile, store
from sherpa.ingest import world_neo4j
from sherpa.ingest.runs import full_run, graph_reflect, ledger_rows
from tests._ingest_stubs import stub_es_index, stub_graph_load
from tests._replace_row import use_offline_rows


@pytest.fixture(autouse=True)
def _stub_pipeline(monkeypatch):
    """`runs.full_run.run` を DB/Neo4j 無しで駆動できるよう周辺を差し替える（happy path 既定）。"""
    use_offline_rows(monkeypatch)
    monkeypatch.setattr(full_run, "world_state", lambda world, progress=None: ("sig", {"a": [1, 2, 3]}))
    monkeypatch.setattr(graph_reflect, "build_world_graph", lambda world: ([], [], []))
    monkeypatch.setattr(full_run, "_build_derived",
                        lambda world, **_kw: {"converted": 0, "failed": 0, "unsupported": 0, "by_ext": {}})
    monkeypatch.setattr(ledger_rows, "_ledger_rows", lambda world, *, sig: [])
    monkeypatch.setattr(world_neo4j, "_env", lambda: {"uri": "bolt://x", "user": "u", "pw": "p"})
    stub_graph_load(monkeypatch, lambda nodes, edges, world, uri, user, pw, plugin_failures=None, unparsed_sources=None, **_kw: (0, 0))
    stub_es_index(monkeypatch,
                        lambda world, content_sig=None, **kw: {"available": True, "indexed": 0, "chunks": 0})
    monkeypatch.setattr(reconcile, "reconcile_derivatives", lambda reflect=True: None)

    @contextlib.contextmanager
    def _noop_lock(world_id):
        yield
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(store, "stage_ledger", lambda world, rows, names, **_kw: len(rows))
    monkeypatch.setattr(store, "switch_ledger", lambda world, **_kw: None)

    captured = {"set_world_sig_calls": [], "set_world_sig_doc_counts": [], "confirmed_manifests": []}

    def _fake_set_world_sig(world, sig, manifest=None, doc_count=None, scan_report=None):
        captured["set_world_sig_calls"].append(sig)
        captured["set_world_sig_doc_counts"].append(doc_count)
    monkeypatch.setattr(store, "set_world_sig", _fake_set_world_sig)

    # ING-2: 成功パス確定に続けて scan_report をキャッシュする（`runs.full_run._run_locked` 参照）。
    # `corpus_docs.scan_report` は内部で `worlds.world_dir`（DB 登録行を読む）を呼ぶため、実行すると
    # このテストの架空 world "w" に対して不要な DB 接続を試みてしまう——両方スタブして DB/ネットワーク
    # 不要という本ファイルの前提を保つ。`document_count`（`confirm_doc_count` の材料・"a" は拡張子
    # 無しで対象外＝0）を持たせる——成功パスは manifest から独立に数え直さず、この値をそのまま使う。
    monkeypatch.setattr(corpus_docs, "scan_report", lambda world, expected_rels=None: {"document_count": 0})
    monkeypatch.setattr(store, "set_scan_report", lambda world, report: None)

    # ING-3: 開始時 INSERT（`start_ingest_run`）→完了時 UPDATE（`finish_ingest_run`）の2段構成
    # （`add_ingest_run` の単発 INSERT を置換）。`downgrade_orphaned_extracting_runs`/
    # `update_ingest_run_progress` も新規の DB 呼び出しなので合わせてスタブする。
    monkeypatch.setattr(store, "downgrade_orphaned_extracting_runs", lambda world=None: [])
    monkeypatch.setattr(store, "update_ingest_run_progress", lambda run_id, progress: None)

    def _fake_start_ingest_run(world, **kw):
        return {"id": 1, "version": world, "layer": "version", "status": "extracting", "created_at": None}
    monkeypatch.setattr(store, "start_ingest_run", _fake_start_ingest_run)

    def _fake_finish_ingest_run(run_id, **kw):
        return {"id": run_id, **kw}
    monkeypatch.setattr(store, "finish_ingest_run", _fake_finish_ingest_run)

    # ING-3: 成功パスの sig/manifest/doc_count/scan_report 確定は run 完了と同一トランザクション
    # （`finish_ingest_run_and_confirm_world`）へ移った——pre-invalidate（`sig=""`）は変わらず
    # `store.set_world_sig` を直接呼ぶが、最終確定（`sig` が実値）はこちらを経由する。テストの
    # 記録先（`captured["set_world_sig_calls"]`）は両方の呼び出し元から同じ形で集める。
    def _fake_finish_and_confirm(run_id, world, *, status, extraction_snapshot=None,
                                 published_snapshot=None, source_doc_ids=None,
                                 sig=None, manifest=None, doc_count=None, scan_report=None, resolve_sig=None, drop=None):
        if sig is not None:
            captured["set_world_sig_calls"].append(sig)
            captured["set_world_sig_doc_counts"].append(doc_count)
            captured["confirmed_manifests"].append(manifest)
        return {"id": run_id, "status": status}
    monkeypatch.setattr(store, "finish_ingest_run_and_confirm_world", _fake_finish_and_confirm)
    return captured
