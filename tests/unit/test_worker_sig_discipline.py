"""`_run_locked` の last_sig 書き込み契約（secRV 再RV round-2・2026-07-14）を DB/Neo4j 無しで pin する。

`tests/unit/test_ingest_worker_flags.py` と同じ流儀（`worker`/`store` 周辺を monkeypatch し外部
サービス非依存）。ここでは呼び出し元（sync/register）を介さず `runs.full_run.run`/`_run_locked` 単体の
契約を検証する:

  (J) `world_state()` が `(None, None)`（world 未解決）を返すと、`_build_derived`/`build_world_graph`
      を一切呼ばず（mutation 前に）即 `status=failed` を返し、`store.set_world_sig` は一度も呼ばれない
      （HIGH-2: TOCTOU 窓での番兵無し進行を防ぐ）。
  (K) 成功パスの署名確定（正しい sig への書き戻し）は `ingest_runs` 記録（`store.add_ingest_run`）が
      **成功した後**に行う（MED-1）。記録が失敗すると例外が伝播し、確定は行われない
      （pre-invalidate の `''` だけが残る＝次回 sync が再試行して記録漏れを拾い直す）。
  (L) `reflect=False`（staging）は成功しても署名を確定しない（MED-2）。pre-invalidate の `''` のまま
      残り、以後の `sync(reflect=True)` が必ず本反映で再構築する。
  (M) `_build_derived()` が `error` を返す（派生生成が公開Gateで拒否された不完全な世代）場合、
      graph/台帳/ES 反映へ進まず即 `status=failed` で終了し、署名は無効化も確定もしない
      （公開の窓の前＝前回の署名のまま＝次回 sync が `prev != sig` で必ず再試行する）。
  (N) `build_world_graph()` が blocked flag（受理済みコード文書の実読込失敗等）を返す場合も (M) と
      同様に graph/台帳反映へ進まず即 `status=failed`・sig 未確定のまま終了する。
"""
from __future__ import annotations

import contextlib
import os

import pytest

from sherpa import corpus_docs, reconcile, store; from sherpa.es import build
from sherpa.ingest import source_scan, world_neo4j; from sherpa.ingest.runs import full_run, graph_reflect, ledger_rows, change_sync
from sherpa.routers import ingest_messages
from sherpa.routers.world_admin import run_summary
from tests._replace_row import use_offline_rows
from tests._ingest_stubs import stub_es_index, stub_graph_load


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


def test_sig_none_fails_immediately_without_mutation(monkeypatch, _stub_pipeline):
    """(J) world 未解決＝ mutation 前に即 failed。set_world_sig は一度も呼ばれない。"""
    monkeypatch.setattr(full_run, "world_state", lambda world, progress=None: (None, None))
    build_calls = {"derived": 0, "graph": 0}
    monkeypatch.setattr(full_run, "_build_derived",
                        lambda world, **_kw: build_calls.__setitem__("derived", build_calls["derived"] + 1))
    monkeypatch.setattr(graph_reflect, "build_world_graph",
                        lambda world: build_calls.__setitem__("graph", build_calls["graph"] + 1))

    res = full_run.run("w")

    assert res["status"] == "failed"
    assert res["flags"] == [{"doc": None, "action": "blocked", "reason": "world_unresolved"}]
    assert build_calls == {"derived": 0, "graph": 0}          # 反映/派生生成に一切触れていない
    assert _stub_pipeline["set_world_sig_calls"] == []        # 無効化も確定も呼ばれない（書けるかも不明・触らない）


def _tree_with_locked_folder(monkeypatch, tmp_path, published: list[str]):
    """読める資料 `ok/a.txt` と、読めなくするフォルダ `sys1/locked`（中に `b.txt`）を置き、前回確定した明細を `published` にする。"""
    (tmp_path / "ok").mkdir()
    (tmp_path / "ok" / "a.txt").write_text("a", encoding="utf-8")
    locked = tmp_path / "sys1" / "locked"
    locked.mkdir(parents=True)
    (locked / "b.txt").write_text("b", encoding="utf-8")
    monkeypatch.setattr(full_run, "world_state",
                        lambda world, progress=None: source_scan._state_of(world, source_scan._scan_walk(tmp_path)))
    monkeypatch.setattr(store, "get_world", lambda world, **_kw: {"last_manifest": {rel: [1, 2, 3] for rel in published}})
    return locked


@pytest.mark.skipif(os.geteuid() == 0, reason="root は権限を外したフォルダも読める")
def test_unreadable_folder_stops_before_publishing(monkeypatch, tmp_path, _stub_pipeline):
    """前回公開した文書がある下のフォルダを読めないと、その文書を無くなったものとして公開せず、派生・グラフに触れずに failed で止め、
    読めなかったフォルダを利用者向けの一文に出す（署名は無効化も確定もしない＝前回の公開のまま）。"""
    locked = _tree_with_locked_folder(monkeypatch, tmp_path, ["ok/a.txt", "sys1/locked/b.txt"])
    build_calls = {"derived": 0, "graph": 0}
    monkeypatch.setattr(full_run, "_build_derived",
                        lambda world, **_kw: build_calls.__setitem__("derived", build_calls["derived"] + 1))
    monkeypatch.setattr(graph_reflect, "build_world_graph",
                        lambda world: build_calls.__setitem__("graph", build_calls["graph"] + 1))

    locked.chmod(0)
    try:
        res = full_run.run("w")
    finally:
        locked.chmod(0o755)

    assert res["status"] == "failed"
    assert res["flags"] == [{"doc": "sys1/locked", "action": "blocked", "reason": "unreadable_folder"}]
    assert build_calls == {"derived": 0, "graph": 0}
    assert _stub_pipeline["set_world_sig_calls"] == []
    warns, blocked = run_summary._warns_and_blocked(res["flags"])
    message = ingest_messages.last_failure_message("failed", warns, blocked)
    assert "sys1/locked" in message and "読み取れなかった" in message


@pytest.mark.skipif(os.geteuid() == 0, reason="root は権限を外したフォルダも読める")
def test_unreadable_folder_without_published_documents_does_not_stop_other_updates(monkeypatch, tmp_path, _stub_pipeline):
    """読めないフォルダの下に前回公開した文書が無ければ止めず、ほかの資料の追加は反映する（読めないことは走査の注記に任せる）。"""
    locked = _tree_with_locked_folder(monkeypatch, tmp_path, ["ok/a.txt"])
    (tmp_path / "ok" / "new.txt").write_text("n", encoding="utf-8")

    locked.chmod(0)
    try:
        res = full_run.run("w")
    finally:
        locked.chmod(0o755)

    assert res["status"] in ("auto_published", "auto_published_with_flags")
    assert not [f for f in res["flags"] if f.get("reason") == "unreadable_folder"]
    assert "ok/new.txt" in _stub_pipeline["confirmed_manifests"][-1]


def test_success_path_confirms_sig_only_after_record_succeeds(_stub_pipeline):
    """(K・happy path) 正常時は pre-invalidate('')→記録→確定(sig) の順で `set_world_sig` が2回呼ばれる。

    確定呼び出しの `doc_count` は直前の `scan_report()`（本fixtureのスタブ）が返す `document_count`
    をそのまま使う（成功パスは `manifest_doctype_count()` を別途呼ばない）。
    """
    res = full_run.run("w")

    assert res["status"] in ("auto_published", "auto_published_with_flags")
    assert _stub_pipeline["set_world_sig_calls"] == ["", "sig"]
    assert _stub_pipeline["set_world_sig_doc_counts"] == [None, 0]


def test_record_failure_leaves_sig_unconfirmed(monkeypatch, _stub_pipeline):
    """(K) `ingest_runs` 記録（成功パスは `finish_ingest_run_and_confirm_world`）が失敗すると
    例外が伝播し、正しい sig への確定は行われない（MED-1・記録と sig 確定は同一トランザクション
    のため、この関数の失敗は sig 確定自体も道連れにする）。"""
    def _boom_finish_and_confirm(run_id, world, **kw):
        raise RuntimeError("add_ingest_run fault (record failure)")
    monkeypatch.setattr(store, "finish_ingest_run_and_confirm_world", _boom_finish_and_confirm)

    with pytest.raises(RuntimeError, match="record failure"):
        full_run.run("w")

    # pre-invalidate（''）だけが書かれ、記録失敗のため確定（2回目・sig）は呼ばれていない
    assert _stub_pipeline["set_world_sig_calls"] == [""]


def test_pg_replace_failure_marks_exception_as_already_recorded(monkeypatch, _stub_pipeline):
    """台帳の見せる番号の切り替え（`store.switch_ledger`）失敗時は理由付きで `ingest_runs` に記録した
    うえで、元の例外に `_sherpa_ingest_run_recorded` 属性を付けて re-raise する——
    呼び出し元（`routers/world_admin/base.py::_run_worker_or_503` 等）が同じ失敗を汎用な理由で
    二重記録しないための目印（1回の取り込みで ingest_runs に2件残る事故を防ぐ）。

    run 自体は `failed` のままでも、`published_snapshot` には Neo4j へ実際に反映済みの
    nodes/edges を記録する——台帳 replace の失敗は Neo4j 側の巻き戻しを伴わないため、
    `get_latest_published_run_summary` が返す「今実際に Neo4j にある内容」を、この run が新世代の
    まま止めてしまわないようにする。
    """
    stub_graph_load(monkeypatch, lambda nodes, edges, world, uri, user, pw, plugin_failures=None, unparsed_sources=None, **_kw: (4, 6))

    def _boom_switch(world, **_kw):
        raise RuntimeError("pg_replace fault")
    monkeypatch.setattr(store, "stage_ledger", lambda world, rows, names, **_kw: len(rows))
    monkeypatch.setattr(store, "switch_ledger", _boom_switch)

    recorded = []

    def _fake_finish_ingest_run(run_id, **kw):
        recorded.append(kw)
        return {"id": run_id, **kw}
    monkeypatch.setattr(store, "finish_ingest_run", _fake_finish_ingest_run)

    with pytest.raises(RuntimeError, match="pg_replace fault") as ei:
        full_run.run("w")

    assert getattr(ei.value, "_sherpa_ingest_run_recorded", False) is True
    assert recorded and recorded[0]["status"] == "failed"
    assert recorded[0]["extraction_snapshot"]["stage"] == "pg_replace"
    assert recorded[0]["published_snapshot"] == {"nodes": 4, "edges": 6}


def test_reflect_false_does_not_confirm_sig(_stub_pipeline):
    """(L) `reflect=False`（staging）は成功しても署名を確定しない（MED-2）。pre-invalidate のままにする。"""
    res = full_run.run("w", reflect=False)

    assert res["status"] == "extracting"
    assert _stub_pipeline["set_world_sig_calls"] == [""]      # 確定（sig）は呼ばれない＝ '' のまま残る


def test_build_derived_error_blocks_downstream_and_leaves_sig_unconfirmed(monkeypatch, _stub_pipeline):
    """(M) 派生生成が公開Gateで拒否された（`error`付き）場合、graph構築・台帳・ES反映へ進まず、
    正しいsigへの確定も行わない（旧派生content(A)を基に新sig(B)を確定してしまう事故を防ぐ）。"""
    monkeypatch.setattr(full_run, "_build_derived",
                        lambda world, **_kw: {"error": "derived_incomplete:unhandled_failed=1",
                                              "unhandled_failed": 1,
                                              "unhandled_failures": [
                                                  {"doc": "broken.xlsx",
                                                   "reason": "unhandled_exception:RuntimeError"}]})
    graph_calls = []
    monkeypatch.setattr(graph_reflect, "build_world_graph", lambda world: graph_calls.append(world) or ([], [], []))
    replace_calls = []
    monkeypatch.setattr(store, "stage_ledger", lambda world, rows, names, **_kw: replace_calls.append(rows) or len(rows))
    monkeypatch.setattr(store, "switch_ledger", lambda world, **_kw: None)

    res = full_run.run("w")

    assert res["status"] == "failed"
    # per-file の詳細（rel/reason）はもう flags へ複製しない（`failed_files`
    # ＝`_failed_files_summary` が単一の出所・200件上限で集約する）。flags には集約 warn だけが残る。
    assert res["flags"] == [{"doc": None, "action": "warn", "reason": "office_md:derived_incomplete:unhandled_failed=1"}]
    # 情報は失われていない——`failed_files`（capped 集約）に broken.xlsx が残る。
    assert res["run"]["extraction_snapshot"]["failed_files"]["items"] == [
        {"doc": "broken.xlsx", "stage": "unhandled", "reason": "other", "detail": "unhandled_exception:RuntimeError"}]
    assert graph_calls == []                                  # graph構築へ進んでいない
    assert replace_calls == []                                # 台帳更新へも進んでいない
    assert _stub_pipeline["set_world_sig_calls"] == []         # 公開の窓に入っていない＝無効化も確定もしない（前回の署名のまま）


def test_unreadable_code_file_blocks_downstream_and_leaves_sig_unconfirmed(monkeypatch, _stub_pipeline):
    """受理済みコード文書の実読込失敗（`world_graph.build_world` が返す blocked flag）は
    graph反映・台帳書込へ進まず即 failed で終了し、正しい sig への確定も行わない（fail-closed・
    部分グラフを確定しない）。`corpus_docs.classify_document` の既定 accepts の短絡では検知
    できない失敗を、実際に読み込む Pass1（`build_world_graph`）の結果から worker が受け取って
    run 全体の失敗として扱う。復旧後の次回 sync は sig 不一致で必ず全再構築される。
    """
    monkeypatch.setattr(graph_reflect, "build_world_graph",
                        lambda world: ([], [], [{"doc": "案件A/BADPROG.cbl",
                                                 "reason": "unreadable_code_file", "action": "blocked"}]))
    replace_calls = []
    monkeypatch.setattr(store, "stage_ledger", lambda world, rows, names, **_kw: replace_calls.append(rows) or len(rows))
    monkeypatch.setattr(store, "switch_ledger", lambda world, **_kw: None)

    res = full_run.run("w")

    assert res["status"] == "failed"
    assert res["flags"] == [{"doc": "案件A/BADPROG.cbl", "reason": "unreadable_code_file", "action": "blocked"}]
    assert replace_calls == []                                # 台帳更新へ進んでいない（部分グラフを確定しない）
    assert _stub_pipeline["set_world_sig_calls"] == []         # 公開の窓に入っていない＝無効化も確定もしない（前回の署名のまま）


def test_graph_reflect_failure_reason_is_logged_as_one_error_line(monkeypatch, _stub_pipeline, caplog):
    """Neo4j への反映が失敗したら、DB の記録だけでなくログにも理由（例外名@接続先）を ERROR 1 行で残す。"""
    def _boom(*a, **k):
        raise ConnectionError("down")
    stub_graph_load(monkeypatch, _boom)

    with caplog.at_level("ERROR", logger="sherpa.ingest.convert"):
        res = full_run.run("w")

    assert res["status"] == "failed"
    lines = [r.getMessage() for r in caplog.records if r.levelname == "ERROR" and "取り込みが失敗しました" in r.getMessage()]
    assert len(lines) == 1 and "graph_reflect_failed:ConnectionError@" in lines[0] and "world=w" in lines[0]


def test_graph_write_memory_exhaustion_reason_names_the_settings_to_raise(monkeypatch, _stub_pipeline, caplog):
    """Neo4j の 1 回の書き込みがメモリの上限に当たった失敗は、失敗の記録・ログに『書き込みのメモリ不足』と上げる設定名を残す。"""
    class _PoolExhausted(Exception):                 # Neo4j ドライバの TransientError（外部境界）の代わり
        code = "Neo.TransientError.General.MemoryPoolOutOfMemoryError"

    def _boom(*a, **k):
        raise _PoolExhausted("The allocation of an extra 2.0 MiB would use more than the limit 896.0 MiB")
    stub_graph_load(monkeypatch, _boom)

    with caplog.at_level("ERROR", logger="sherpa.ingest.convert"):
        res = full_run.run("w")

    assert res["status"] == "failed"
    reason = res["flags"][0]["reason"]
    assert reason.startswith("graph_reflect_failed:MemoryPoolOutOfMemoryError@")
    assert "メモリが足りません" in reason and "SHERPA_NEO4J_HEAP_FIXED" in reason and "SHERPA_NEO4J_TX_MEMORY_MAX" in reason
    lines = [r.getMessage() for r in caplog.records if r.levelname == "ERROR" and "取り込みが失敗しました" in r.getMessage()]
    assert len(lines) == 1 and "SHERPA_NEO4J_HEAP_FIXED" in lines[0]


def test_is_memory_pool_error_matches_code_or_message_only():
    class _E(Exception):
        code = "Neo.TransientError.General.MemoryPoolOutOfMemoryError"
    assert world_neo4j.is_memory_pool_error(_E("x"))
    assert world_neo4j.is_memory_pool_error(RuntimeError("Neo.TransientError.General.MemoryPoolOutOfMemoryError: ..."))
    assert not world_neo4j.is_memory_pool_error(ConnectionError("down"))


def test_build_derived_error_then_next_sync_retries(monkeypatch, _stub_pipeline):
    """(M) 1回目のsyncでbuild_derivedが失敗してsigが未確定のままだと、2回目のsyncは
    `prev != sig` により必ず全再構築（run）へ入り直す（既存派生A・更新原本Bのシナリオ）。"""
    db_row = {"last_sig": "sig-A", "last_manifest": {"a": [1, 2, 3]}, "last_doc_count": 1}
    monkeypatch.setattr(store, "get_world", lambda world: dict(db_row))

    def _fake_set_world_sig(world, sig, manifest=None, doc_count=None, scan_report=None):
        _stub_pipeline["set_world_sig_calls"].append(sig)
        db_row["last_sig"] = sig                              # 実際のDB行の更新を模擬する
    monkeypatch.setattr(store, "set_world_sig", _fake_set_world_sig)

    # ING-3: 成功確定は `finish_ingest_run_and_confirm_world` 経由（`set_world_sig` 単体は
    # pre-invalidate 専用に残る）——ここでも db_row への反映を模擬する。
    def _fake_finish_and_confirm(run_id, world, *, status, extraction_snapshot=None,
                                 published_snapshot=None, source_doc_ids=None,
                                 sig=None, manifest=None, doc_count=None, scan_report=None, resolve_sig=None, drop=None):
        if sig is not None:
            _stub_pipeline["set_world_sig_calls"].append(sig)
            db_row["last_sig"] = sig
        return {"id": run_id, "status": status}
    monkeypatch.setattr(store, "finish_ingest_run_and_confirm_world", _fake_finish_and_confirm)
    monkeypatch.setattr(change_sync, "_derived_stale", lambda world: False)
    monkeypatch.setattr(full_run, "world_state", lambda world, progress=None: ("sig-B", {"a": [1, 2, 3]}))  # 原本はBへ更新済み

    build_derived_calls = []

    def _failing_build_derived(world, **_kw):
        build_derived_calls.append(_kw)
        return {"error": "derived_incomplete:unhandled_failed=1", "unhandled_failed": 1, "unhandled_failures": []}
    monkeypatch.setattr(full_run, "_build_derived", _failing_build_derived)

    res1 = change_sync.sync("w")
    assert res1["status"] == "failed" and res1["changed"] is True
    assert db_row["last_sig"] == "sig-A"                      # 公開の窓に入っていない＝前回の署名のまま（Bへ確定していない）
    assert len(build_derived_calls) == 1

    # 2回目のsync: last_sig("sig-A")と実際の原本sig("sig-B")が不一致＝分岐⓪で必ずrun()が再試行される。
    def _succeeding_build_derived(world, **_kw):
        build_derived_calls.append(_kw)
        return {"converted": 1, "failed": 0, "unsupported": 0, "by_ext": {}}
    monkeypatch.setattr(full_run, "_build_derived", _succeeding_build_derived)

    res2 = change_sync.sync("w")
    assert len(build_derived_calls) == 2                      # 再試行された
    assert res2["status"] in ("auto_published", "auto_published_with_flags")
    assert db_row["last_sig"] == "sig-B"                      # 今度は正しく確定する


def test_build_derived_publish_rename_failure_leaves_sig_unconfirmed_and_retries(monkeypatch, _stub_pipeline):
    """後半 rename（staging→target）失敗（`derived.publish.build_derived` が `derived_publish_failed:*`
    を返す経路・派生ディレクトリ自体は `_publish_staging` のロールバックで旧内容のまま残る＝
    `tests/unit/test_office_md.py::test_publish_failure_after_retire_rolls_back_old_derived_content`
    で確認済み）でも、(M) と同じく sig は確定せず、次回 sync が必ず再試行することを worker 側で
    確認する。"""
    db_row = {"last_sig": "sig-A", "last_manifest": {"a": [1, 2, 3]}, "last_doc_count": 1}
    monkeypatch.setattr(store, "get_world", lambda world: dict(db_row))

    def _fake_set_world_sig(world, sig, manifest=None, doc_count=None, scan_report=None):
        _stub_pipeline["set_world_sig_calls"].append(sig)
        db_row["last_sig"] = sig
    monkeypatch.setattr(store, "set_world_sig", _fake_set_world_sig)

    def _fake_finish_and_confirm(run_id, world, *, status, extraction_snapshot=None,
                                 published_snapshot=None, source_doc_ids=None,
                                 sig=None, manifest=None, doc_count=None, scan_report=None, resolve_sig=None, drop=None):
        if sig is not None:
            _stub_pipeline["set_world_sig_calls"].append(sig)
            db_row["last_sig"] = sig
        return {"id": run_id, "status": status}
    monkeypatch.setattr(store, "finish_ingest_run_and_confirm_world", _fake_finish_and_confirm)
    monkeypatch.setattr(change_sync, "_derived_stale", lambda world: False)
    monkeypatch.setattr(full_run, "world_state", lambda world, progress=None: ("sig-B", {"a": [1, 2, 3]}))

    build_derived_calls = []

    def _failing_build_derived(world, **_kw):
        build_derived_calls.append(_kw)
        return {"error": "derived_publish_failed:OSError", "unhandled_failures": []}
    monkeypatch.setattr(full_run, "_build_derived", _failing_build_derived)

    res1 = change_sync.sync("w")
    assert res1["status"] == "failed" and res1["changed"] is True
    assert db_row["last_sig"] == "sig-A"                      # 公開の窓に入っていない＝前回の署名のまま（Bへ確定しない）
    assert len(build_derived_calls) == 1

    def _succeeding_build_derived(world, **_kw):
        build_derived_calls.append(_kw)
        return {"converted": 1, "failed": 0, "unsupported": 0, "by_ext": {}}
    monkeypatch.setattr(full_run, "_build_derived", _succeeding_build_derived)

    res2 = change_sync.sync("w")
    assert len(build_derived_calls) == 2                      # 必ず再試行される
    assert res2["status"] in ("auto_published", "auto_published_with_flags")
    assert db_row["last_sig"] == "sig-B"


def test_es_index_world_reuses_scan_sig_not_recomputed(monkeypatch, _stub_pipeline):
    """(B3) `run()` が ES へ渡す `content_sig` は冒頭 `world_state()` で確定した `sig` を
    そのまま使う——`world_signature()` を再計算して別の署名を渡さない（全木の二重走査・
    ABA での PG/ES 署名不一致を防ぐ）。"""
    monkeypatch.setattr(full_run, "world_state",
                        lambda world, progress=None: ("scan-sig", {"a": [1, 2, 3]}))

    captured_content_sig = []

    def _fake_index_world(world, content_sig=None, **kw):
        captured_content_sig.append(content_sig)
        return {"available": True, "indexed": 0, "chunks": 0}
    stub_es_index(monkeypatch, _fake_index_world)

    res = full_run.run("w")

    assert res["status"] in ("auto_published", "auto_published_with_flags")
    assert captured_content_sig == ["scan-sig"]
