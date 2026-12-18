"""取り込みオーケストレーション 受け入れ（鏡モデル・即反映ライブ鏡）。

worker が world を1回スキャン→台帳(走査)＋world グラフを作り、`ingest_runs` に記録する。
グラフ構築は PG/Neo4j 不要（`build_world_graph`）。run/endpoint は要 Postgres（無ければ skip）・
反映は要 Neo4j（reflect=False なら不要）。
"""
from __future__ import annotations

import pytest

import _world_setup  # noqa: F401  (sets cwd/fixtures env)
from _world_registry import register_test_world
from _world_setup import TEST_WORLD_ID
from sherpa import store
from sherpa.ingest.runs import graph_reflect, full_run

# 実 world と衝突しないテスト専用 world_id（2026-07-03 インシデント対応の v1→pytest-v1 移行）。
# 本ファイルは runs.full_run.run(reflect=True) で**共有 Neo4j に書く**ため、固定 'v1' のままだと
# 同名の実 world を破壊し得る＋セッション終了掃除（_world_registry）の対象外になる。
V = TEST_WORLD_ID
register_test_world(V)


def _pg_up():
    try:
        store.list_documents(V)
        return True
    except Exception:
        return False


def test_build_world_graph_is_clean():
    """world グラフ構築（骨格＋言及エッジ・S3 で意味層/REALIZES 撤去済み）が曖昧なく解決する（PG/Neo4j 不要）。"""
    nodes, edges, flags = graph_reflect.build_world_graph(V)
    assert nodes and edges and flags == []
    assert any(n["label"] == "Module" and n["name"] == "TAXCALC" for n in nodes)


def test_unknown_world_blocks():
    nodes, edges, flags = graph_reflect.build_world_graph("nope")
    assert nodes == [] and edges == []
    assert any(f.get("reason") == "world_unresolved" and f.get("action") == "blocked" for f in flags)


def test_run_writes_ledger_and_records_run():
    """runs.full_run.run（reflect=False）が台帳を書き、run を記録（staging のみ＝published_at なし）。"""
    if not _pg_up():
        pytest.skip("PG 未起動")
    res = full_run.run(V, reflect=False)
    assert res["ledger"] > 0 and res["status"] == "extracting"
    assert store.list_documents(V)                       # 台帳が書かれた（doc_id＝rel_path）
    names = {r["name"] for r in store.list_documents(V)}
    assert "4期/03_開発/01_ソース/TAXCALC.cbl" in names
    runs = store.list_ingest_runs(V)
    assert runs and runs[0]["status"] == "extracting" and runs[0]["version"] == V   # 行キー version は DB 列名由来（不変）
    assert runs[0]["published_at"] is None


def test_list_document_worlds_includes_worlds_with_ledger_rows():
    """バッチ2・3番（2026-07-03）: `store.list_document_worlds()` は documents に行がある world を
    重複無く返す（reconcile の孤児判定が使う一覧取得・実 Postgres で確認）。"""
    if not _pg_up():
        pytest.skip("PG 未起動")
    full_run.run(V, reflect=False)                          # V="v1" の台帳行を確定させる
    worlds_present = store.list_document_worlds()
    assert V in worlds_present
    assert len(worlds_present) == len(set(worlds_present))   # 重複無し


def test_run_reflects_to_neo4j_when_available():
    """reflect=True で world をクリーン rebuild（Neo4j 無ければ failed・台帳は確定）。"""
    if not _pg_up():
        pytest.skip("PG 未起動")
    res = full_run.run(V)
    assert res["status"] in ("auto_published", "auto_published_with_flags", "failed")
    assert res["ledger"] > 0                              # 反映可否によらず台帳は確定


def test_run_records_stage_timings_and_counts_with_real_corpus():
    """STAT-3 S5: fixtures での実取り込みで `stage_timings`（全段・elapsed_ms>=0）と
    `counts`（scanned>=targeted>=converted+failed+unsupported）が埋まる（受入条件）。"""
    if not _pg_up():
        pytest.skip("PG 未起動")
    res = full_run.run(V)
    assert res["status"] in ("auto_published", "auto_published_with_flags", "failed")
    snap = res["run"]["extraction_snapshot"]

    st = snap["stage_timings"]
    for stage in ("scanning", "office_md", "graph_build"):
        assert stage in st, f"stage_timings に {stage} が無い"
        assert st[stage]["started_at"] and st[stage]["finished_at"]
        assert st[stage]["elapsed_ms"] >= 0
    if res["status"] != "failed":
        # Neo4j 未起動なら graph_build/es_index/finalize の途中で failed になり得る
        # （`_pg_up` は PG のみ確認・Neo4j 到達不能ならここから先は skip 相当）。
        for stage in ("es_index", "finalize"):
            assert stage in st and st[stage]["finished_at"] and st[stage]["elapsed_ms"] >= 0

    counts = snap["counts"]
    assert counts["scan_passes"] == 1
    assert counts["scanned"] >= counts["targeted"]
    assert counts["targeted"] >= counts["converted"] + counts["failed"] + counts["unsupported"]
    assert counts["legacy_converted"] >= 0 and counts["legacy_failed"] >= 0
    conversion = counts["conversion"]
    assert conversion["targeted"] >= conversion["completed"]
    assert conversion["actual"] + conversion["cache_restored"] == conversion["completed"]
    assert conversion["wall_ms"] >= 0 and conversion["actual_cumulative_ms"] >= 0
    assert conversion["cache_restore_ms"] >= 0
    assert conversion["prefetch"]["converted"] >= 0
    assert conversion["prefetch"]["child_cumulative_ms"] >= 0
    assert conversion["content_cache_restored"]["count"] is None
    assert conversion["content_cache_restored"]["unavailable_reason"]
    assert isinstance(counts["scale"]["formats"], dict)
    assert counts["scale"]["graph"]["nodes"] >= 0
    assert counts["scale"]["graph"]["edges"] >= 0
    if "embedding" in counts:
        embedding = counts["embedding"]
        wall = embedding["wall_ms"]
        assert wall["api_wait"] + wall["cache_lookup"] + wall["other"] == wall["total"]
        if "embed_elapsed_ms" in counts:
            assert wall["total"] == counts["embed_elapsed_ms"]
        assert embedding["new"] >= 0 and embedding["api_cumulative_ms"] >= 0
        assert embedding["reused"]["unavailable_reason"]
        assert counts["scale"]["embedding"] == {
            "bundles": embedding["bundle_count"],
            "distinct_inputs": embedding["distinct_inputs"],
        }


def test_rerun_endpoint_and_runs(auth_disabled, monkeypatch):
    """ING-3: `/ingest/rerun` は即受付（依頼を積むだけ・run_id・joined）。完了状況は `/ingest/runs` の
    該当 run（`run_id` で照合）をポーリングして確認する（`GET /worlds/{wid}/status` は
    `worlds` テーブルへの登録〔root_path 付き〕が要るが、本ファイルの world は
    `runs.full_run.run()` 直呼びのみで作られ登録されていないため使えない）。"""
    import time

    if not _pg_up():
        pytest.skip("PG 未起動")
    # reflect=False の試験が残す処理中の行と、再取り込みの受付を分ける。
    world = f"{V}-rerun"
    register_test_world(world)
    monkeypatch.setenv("SHERPA_TEST_WORLD_ID", world)
    from fastapi.testclient import TestClient
    from sherpa.api import app
    c = TestClient(app)
    r = c.post("/ingest/rerun", json={"world": world})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["ok"] is True and body["world_id"] == world
    assert body["run_id"] is not None

    from _ingest_queue import drain_ingest_queue
    deadline = time.monotonic() + 60.0
    run = None
    while time.monotonic() < deadline:
        drain_ingest_queue()                                   # 受付は依頼を積むだけ。ワーカーが拾う 1 件の関数を直接呼ぶ
        runs = c.get("/ingest/runs", params={"world": world}).json()["runs"]
        run = next((x for x in runs if x["id"] == body["run_id"]), None)
        if run is not None and run["status"] not in ("queued", "extracting"):
            break
        time.sleep(0.2)
    assert run is not None, f"取り込みが完了しませんでした: run_id={body['run_id']}"
    assert run["status"] in ("auto_published", "auto_published_with_flags", "failed")
    assert run.get("source_doc_ids")                      # 反映可否によらず台帳は確定（ledger > 0 相当）

    assert c.post("/ingest/rerun", json={"world": "../bad"}).status_code == 422
    runs = c.get("/ingest/runs", params={"world": world}).json()["runs"]
    assert runs and "original_path" not in runs[0]         # 物理パスを出さない
