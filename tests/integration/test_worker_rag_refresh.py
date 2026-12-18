"""sherpa/ingest/rag_render/ の v1alpha7 実装と取り込みの回（`ingest/runs/`）の分岐②③配線を、実xlsxの往復
（`derived.publish.build_derived` → `runs.change_sync.sync()`）で結合検証する。

`runs.change_sync.sync()`（公開エントリポイント）を通して駆動し、分岐選択そのものも検証対象に含める。
DB/Neo4j には接続しない（`store.get_world`/`store.world_lock`/`runs.full_run.world_state`/
`runs.change_sync._derived_stale`/`runs.full_run.run`/`runs.full_run._run_locked`／`world_neo4j.check_graph_counts`/
`world_neo4j.load_world` を monkeypatch——rag/evidence/document_ir いずれの drift も
`_reflect_graph_after_rag_rewrite` 経由で `load_world` へ実 Neo4j 接続するため）。ES は
`index_world` を monkeypatch し、実 ES には接続しない
（`index_world` を短絡しても bulk 成功後の `confirm_human_md_meta` は別経路で `_req` へ
GET/PUT する——通信の境界である `es.base._req` 自体もフェイクへ差し替える・
`_fake_es_meta_req` 参照）。
"""
from __future__ import annotations

import contextlib
import json
import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import openpyxl
import pytest

from sherpa import build_marks, corpus_docs, json_io, store, text_encoding, worlds; from sherpa.es import build, missing_vectors, base as es_base, freshness, rag_chunks
from sherpa.ingest import evidence_ir as IR
from sherpa.ingest.rag_render import base
from sherpa.ingest import world_graph, world_neo4j; from sherpa.ingest.runs import full_run, change_sync, rag_rewrite; from sherpa.ingest.derived import refresh, publish, sigs
from tests._replace_row import offline_row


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


def _force_rag_drift(dmd):
    """原本不変のまま renderer/chunker 版だけが上がった状況を、marker 内容をずらして再現する。"""
    marker = dmd / ".rag_sig"
    marker.write_text(marker.read_text(encoding="utf-8") + ";simulated-version-bump", encoding="utf-8")


def _force_evidence_ir_drift(dmd):
    marker = dmd / ".evidence_ir_sig"
    marker.write_text(marker.read_text(encoding="utf-8") + ";simulated-version-bump", encoding="utf-8")


def _force_document_ir_drift(dmd):
    """document_ir 版だけが独立に上がった状況（例: XLSX抽出器の版更新）を、marker 内容を
    ずらして再現する（`_force_rag_drift`/`_force_evidence_ir_drift` と同型）。"""
    marker = dmd / ".document_ir_sig"
    marker.write_text(marker.read_text(encoding="utf-8") + ";simulated-version-bump", encoding="utf-8")


def _build_world_with_asset(tmp_path):
    """`_build_world` に、`.assets/` 再生成を直接検証するための raster 画像（PNG）を1点追加した版。
    プレーンな xlsx だけでは shape-fill/picture のような asset を一切生成しない
    （実測確認済み）ため、`.assets` の再生成テストには raster 原本が要る。"""
    wd, dmd = _build_world(tmp_path)
    from PIL import Image
    Image.new("RGB", (4, 4), color="blue").save(wd / "scan.png")
    rep = publish.build_derived(wd, dmd, row=offline_row("w"))
    assert rep["evidence_ir_failed"] == 0 and rep["rag_failed"] == 0
    return wd, dmd


def _rag(dmd):
    """`.rag.md`／`.rag_chunks.jsonl`／`.assets/` は rag 層（dmd＝md 層の兄弟・§8.1 三階層）。"""
    return dmd.parent / "rag"


def _ir(dmd):
    """`.evidence.json`／`.derived.json` は ir 層（dmd＝md 層の兄弟・§8.1 三階層）。"""
    return dmd.parent / "ir"


def _no_full_run(world, **kw):
    raise AssertionError("全再構築（run/_run_locked）は呼ばれない前提のテストで呼ばれた")


def _fake_es_meta_req(calls: list):
    """`es.base._req` の外部境界フェイク（実 ES への通信を遮断する）。`index_world` 自体は
    個別に `es.build.index_world` を差し替えて短絡するため、ここまで来るのは
    `index_world_with_human_md_holdback` が bulk 成功後に呼ぶ
    `es.freshness.confirm_human_md_meta`（`_index_meta` の GET→`_meta` 書き直しの PUT）だけの想定。
    呼び出しを `calls` へ `(method, path)` で記録し、テスト側で「フェイクだけで完結した
    （実 ES へは一切通信していない）」ことを確認できるようにする。"""
    def _req(method, path, body=None, **kw):
        calls.append((method, path))
        return {}
    return _req


def _apply_world_monkeypatches(monkeypatch, wd, dmd) -> list:
    monkeypatch.setattr(worlds, "world_dir", lambda world: wd)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)
    # 本番の値（True）だと `_refresh_derived_representations`/`_reindex_after_rag_rewrite` が
    # `index_world_with_human_md_holdback` 経由で ES へ触れにいく——本ファイルの docstring が
    # 明言する「実 ES には接続しない」前提を保つため、既定で成功を返すダミーへ差し替える
    # （ES 反映の成否そのものを見るテストは各テストが個別に上書きする）。
    monkeypatch.setattr(build, "index_world",
                        lambda world, content_sig=None, **kw: {"available": True, "indexed": 1, "chunks": 1})
    monkeypatch.setattr(missing_vectors, "fill_missing_vectors",
                        lambda world, settings=None, **kw: {"available": True, "filled": 0, "missing": 0})
    # `index_world` を短絡しても、bulk 成功後の `confirm_human_md_meta`（`_meta.human_md_sig` の
    # 書き直し）は `es.base._req` で実 ES へ GET/PUT する別経路——通信の境界（`_req`）自体を
    # フェイクへ差し替え、実 ES の索引メタデータを書き換えないようにする（Codex RV 是正）。
    req_calls: list = []
    monkeypatch.setattr(es_base, "_req", _fake_es_meta_req(req_calls))

    monkeypatch.setattr(full_run, "world_state", lambda world, **kw: ("sig", {}))
    monkeypatch.setattr(store, "get_world",
                         lambda world: {"last_sig": "sig", "last_manifest": {}, "last_doc_count": 0,
                                        "last_scan_report": text_encoding.stamp_detect_version(corpus_docs.empty_scan_report())})
    monkeypatch.setattr(change_sync, "_derived_stale", lambda world: False)
    # グラフ修復（`check_graph_counts`）も実 Neo4j に触れる——world_id "w" は実 Neo4j に無いため
    # モックしなければ「スタンプ無し」と判定され、このファイルの docstring が明言する「実 Neo4j に
    # 触れない」前提を破って実際に投入してしまう。整合済み（None）を返し評価対象外に保つ。
    monkeypatch.setattr(world_neo4j, "check_graph_counts", lambda *a, **kw: None)
    # rag drift/evidence drift/document_ir drift のいずれも `_refresh_derived_representations` の
    # 最後で `_reflect_graph_after_rag_rewrite`（RAG_ES の設定に関わらず常に呼ぶ）→
    # `world_neo4j.load_world` へ実 Neo4j 接続する（Codex RV 2巡目是正・sweep で検出）。
    # `runs.graph_reflect._reflect_graph_after_rag_rewrite` 自体は差し替えない
    # （`test_llm_rag_rewrite_reflects_mention_edges_in_graph` が言及エッジの中身を検証するため
    # `build_world_graph` は実際に走らせる必要がある）——最後の送信先だけ差し替える。
    # グラフの中身を見るテスト（同上）は `load_world` を自前でさらに上書きする。
    monkeypatch.setattr(world_neo4j, "load_world", lambda nodes, edges, world, uri, user, pw, **_kw: (len(nodes), len(edges)))

    @contextlib.contextmanager
    def _noop_lock(world_id):
        yield
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: False)
    # 全再構築（`run()`／sidecar欠落フォールバックの`_run_locked()`）はどちらも既定で未使用の
    # 前提を明示する（このfixtureを使う各テストが drift/sidecar 状態を個別に設定する）。
    monkeypatch.setattr(full_run, "run", _no_full_run)
    monkeypatch.setattr(full_run, "_run_locked", _no_full_run)
    return req_calls


@pytest.fixture
def _world(tmp_path, monkeypatch):
    wd, dmd = _build_world(tmp_path)
    req_calls = _apply_world_monkeypatches(monkeypatch, wd, dmd)
    return {"wd": wd, "dmd": dmd, "req_calls": req_calls}


@pytest.fixture
def _world_with_asset(tmp_path, monkeypatch):
    wd, dmd = _build_world_with_asset(tmp_path)
    req_calls = _apply_world_monkeypatches(monkeypatch, wd, dmd)
    return {"wd": wd, "dmd": dmd, "req_calls": req_calls}


def test_rag_refresh_regenerates_once_then_noop(_world_with_asset, monkeypatch):
    """rag drift のみ（renderer/chunker 版だけの更新）は軽量経路 `refresh_rag()` を1回だけ呼び
    （`refresh_evidence_ir()` は呼ばない）、stale 化させた既存の `.rag.md`／`.rag_chunks.jsonl`／
    `.assets` の中身を実際に正しい内容へ置換する（内容不変＝no-opではなく、置換が実際に
    起きたことを直接固定する）。"""
    dmd = _world_with_asset["dmd"]
    correct_md = (_rag(dmd) / "a.xlsx.rag.md").read_text(encoding="utf-8")
    correct_chunks = (_rag(dmd) / "a.xlsx.rag_chunks.jsonl").read_bytes()
    asset_names_before = sorted(p.name for p in (_rag(dmd) / "scan.png.assets").iterdir())
    assert asset_names_before                            # 前提: PNGのassetが少なくとも1件ある

    _force_rag_drift(dmd)
    assert sigs.rag_sig_drift(dmd) is True

    # stale化: 既存の .rag.md／.rag_chunks.jsonl／.assets 中身を壊れた内容で上書きしておく。
    (_rag(dmd) / "a.xlsx.rag.md").write_text("STALE", encoding="utf-8")
    (_rag(dmd) / "a.xlsx.rag_chunks.jsonl").write_text("STALE", encoding="utf-8")
    for name in asset_names_before:
        (_rag(dmd) / "scan.png.assets" / name).write_bytes(b"STALE")

    evidence_calls: list[int] = []
    rag_calls: list[int] = []
    original_refresh_evidence_ir = refresh.refresh_evidence_ir
    original_refresh_rag = refresh.refresh_rag

    def _tracked_refresh_evidence_ir(*a, **kw):
        evidence_calls.append(1)
        return original_refresh_evidence_ir(*a, **kw)

    def _tracked_refresh_rag(*a, **kw):
        rag_calls.append(1)
        return original_refresh_rag(*a, **kw)
    monkeypatch.setattr(refresh, "refresh_evidence_ir", _tracked_refresh_evidence_ir)
    monkeypatch.setattr(refresh, "refresh_rag", _tracked_refresh_rag)

    res = change_sync.sync("w")
    assert res["status"] == "unchanged" and res["changed"] is False
    assert sigs.rag_sig_drift(dmd) is False        # ES(index_world)成功後にworkerが確定する
    assert rag_calls == [1] and evidence_calls == []    # 軽量経路のrefresh_rag()だけが1回呼ばれる
    # 実 ES へは一切通信していない（フェイクの GET/PUT だけで confirm_human_md_meta が完結した）。
    mapping_path = f"/{es_base._index('w')}/_mapping"
    # GET / は ES に届くかの確かめ・末尾の GET は、sync の最後の `read_ingest_no`（索引の取り込み番号の読み出し）
    assert _world_with_asset["req_calls"] == [("GET", mapping_path), ("PUT", mapping_path), ("GET", "/"),
                                              ("GET", mapping_path)]

    assert (_rag(dmd) / "a.xlsx.rag.md").read_text(encoding="utf-8") == correct_md              # 置換された
    assert (_rag(dmd) / "a.xlsx.rag_chunks.jsonl").read_bytes() == correct_chunks
    asset_names_after = sorted(p.name for p in (_rag(dmd) / "scan.png.assets").iterdir())
    assert asset_names_after == asset_names_before      # 同じ内容から再生成＝ファイル名（内容ハッシュ）も同じ
    for name in asset_names_after:
        assert (_rag(dmd) / "scan.png.assets" / name).read_bytes() != b"STALE"                  # 中身は再生成された

    res2 = change_sync.sync("w")
    assert res2["status"] == "unchanged"                 # 直後の再syncはno-op（backfill/ES確認のみ）


def test_rag_refresh_indexes_es_once_with_content_sig(_world, monkeypatch):
    dmd = _world["dmd"]
    _force_rag_drift(dmd)
    calls = []

    def _index_world(world, content_sig=None, **kw):
        calls.append(content_sig)
        return {"available": True, "indexed": 1, "chunks": 1}
    monkeypatch.setattr(build, "index_world", _index_world)

    res = change_sync.sync("w")
    assert res["status"] == "unchanged"
    assert calls == ["sig"]                              # content_sig明示・1回だけ
    assert sigs.rag_sig_drift(dmd) is False          # ES成功→workerがwrite_rag_sig_markerで確定


def test_rag_refresh_es_failure_leaves_marker_for_retry(_world, monkeypatch):
    dmd = _world["dmd"]
    _force_rag_drift(dmd)
    monkeypatch.setattr(build, "index_world", lambda world, content_sig=None, **kw:
                         {"available": True, "indexed": 0, "chunks": 0, "error": "bulk_failed"})

    change_sync.sync("w")
    assert sigs.rag_sig_drift(dmd) is True           # 未確定のまま＝次回syncが再試行する

    # 次回 sync で ES が復旧すれば分岐③からやり直されて収束する（無限ループしない範囲で確認）。
    monkeypatch.setattr(build, "index_world", lambda world, content_sig=None, **kw:
                         {"available": True, "indexed": 1, "chunks": 1})
    change_sync.sync("w")
    assert sigs.rag_sig_drift(dmd) is False          # 2回目のES成功で収束する


def test_llm_rag_rewrite_reflects_mention_edges_in_graph(_world, monkeypatch):
    """rv-s2-mention #1: `.rag.md` の軽量書換え後（`_reindex_after_rag_rewrite`＝`_llm_render_pass`／
    `regenerate_rag_rule_only` が呼ぶ経路）、Neo4j のグラフ（言及エッジ）が追随することを固定する。
    以前は ES だけ更新し `build_world_graph`→`load_world` を経由しないため、言及エッジが陳腐化した
    まま固定されていた。ここでは実際に `world_graph.build_world` が構築した edges が
    `world_neo4j.load_world` へ渡っていることを、SAMPLE への言及エッジの有無で直接確認する。
    """
    wd = _world["wd"]
    dmd = _world["dmd"]
    # `corpus_docs.iter_world_documents` は `.rag.md` の場所を `worlds.derived_rag_dir` で解決する
    # （`derived_md_dir` とは別の getter・§8.1 三階層）——`_apply_world_monkeypatches` は
    # `derived_md_dir` しか差し替えないため、ここで揃えて差し替える（辞書突合の対象決定に効く
    # ため、事前条件確認より前に揃える）。
    monkeypatch.setattr(worlds, "derived_rag_dir", lambda world: _rag(dmd))
    (wd / "sample.cbl").write_text(
        "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. SAMPLE.\n       PROCEDURE DIVISION.\n",
        encoding="utf-8")

    # 事前条件: 書換え前の rag.md は SAMPLE に言及していない＝言及エッジは無い。
    nodes0, edges0, flags0 = world_graph.build_world(wd, "w")
    assert flags0 == []
    assert not [e for e in edges0 if e["type"] == "DOCUMENTS" and e.get("via") == "mention"]

    # LLM 成形／規則版再生成が rag.md を書き換えた状況を模擬する（本文へ SAMPLE への言及を追加）。
    rag_md_path = _rag(dmd) / "a.xlsx.rag.md"
    rag_md_path.write_text(rag_md_path.read_text(encoding="utf-8") + "\nSAMPLE を使う。\n", encoding="utf-8")

    monkeypatch.setattr(world_neo4j, "_env", lambda: {"uri": "bolt://x", "user": "u", "pw": "p"})
    # グラフの持つ印を今の印に揃える（台帳の作り直しへ進まず、グラフの反映だけを見る）
    monkeypatch.setattr(world_neo4j, "read_build_marks_sig",
                        lambda world: world_graph.applied_marks_sig(wd, "w", build_marks.load("w")))
    load_calls = []

    def _fake_load_world(nodes, edges, world, uri, user, pw, **_kw):
        load_calls.append((nodes, edges))
        return (len(nodes), len(edges))
    monkeypatch.setattr(world_neo4j, "load_world", _fake_load_world)

    ok = rag_rewrite._reindex_after_rag_rewrite("w", row=offline_row("w"))
    assert ok is True                                    # ES(index_world)成功（`_world` fixture の既定モック）
    assert len(load_calls) == 1                           # グラフ反映が実際に呼ばれた
    _nodes, edges = load_calls[0]
    dst_cid = world_graph._cid("Module", "w", "sample.cbl", "SAMPLE")
    mentions = [e for e in edges if e["type"] == "DOCUMENTS" and e.get("via") == "mention"
               and e["dst"] == dst_cid]
    assert len(mentions) == 1, "書換え後の rag.md に追随した言及エッジが Neo4j 反映に含まれていない"


def test_document_ir_drift_cascades_to_evidence_and_rag_via_sync(_world):
    """document_ir 版だけが独立に上がった状況（evidence/rag 版は不変）でも、`sync()` 経由で
    document_ir→evidence→rag の順に再生成され、3種の版マーカーがすべて現行値へ更新される
    （`refresh_document_ir` 等の直呼びではなく `runs.change_sync.sync()` 自身を評価対象にする）。"""
    dmd = _world["dmd"]
    _force_document_ir_drift(dmd)
    assert sigs.document_ir_sig_drift(dmd) is True
    assert sigs.evidence_ir_sig_drift(dmd) is False    # evidence/rag自身の版はまだ上がっていない
    assert sigs.rag_sig_drift(dmd) is False

    # 実ファイルを古い（壊れた）内容で上書きし、sync()がマーカーの帳尻合わせだけでなく
    # 実際に中身を再生成したことを確認できるようにする。
    (_ir(dmd) / "a.xlsx.document.json").write_text("stale-document-ir", encoding="utf-8")
    (_ir(dmd) / "a.xlsx.evidence.json").write_text("stale-evidence-ir", encoding="utf-8")
    (_rag(dmd) / "a.xlsx.rag.md").write_text("stale-rag-md", encoding="utf-8")

    res = change_sync.sync("w")
    assert res["status"] == "unchanged" and res["changed"] is False

    # document_ir版が上がっただけでも、evidence/rag自身の版判定によらず両方とも連鎖再生成される。
    assert sigs.document_ir_sig_drift(dmd) is False
    assert sigs.evidence_ir_sig_drift(dmd) is False
    assert sigs.rag_sig_drift(dmd) is False
    assert not (_ir(dmd) / "a.xlsx.document.json").exists()   # Document IR は書かない（古い版の残りは消える）
    assert (_ir(dmd) / "a.xlsx.evidence.json").read_bytes() != b"stale-evidence-ir"
    assert (_rag(dmd) / "a.xlsx.rag.md").read_text(encoding="utf-8") != "stale-rag-md"

    res2 = change_sync.sync("w")
    assert res2["status"] == "unchanged"                    # 直後の再syncはno-op（1回で収束）


def test_sidecar_missing_falls_back_to_full_run_via_sync(_world, monkeypatch):
    """真の sidecar 欠落（`.evidence.json` 削除）は全再構築（`_run_locked`）フォールバックへ倒れる
    ことを `sync()` 経由で確認する。"""
    dmd = _world["dmd"]
    (_ir(dmd) / "a.xlsx.evidence.json").unlink()
    run_calls = []
    monkeypatch.setattr(full_run, "_run_locked", lambda world, **kw: run_calls.append(kw) or
                         {"status": "auto_published", "ledger": 0, "flags": []})
    res = change_sync.sync("w")
    # `op`（PART-6・Webhook 通知の情報用途のみ）: `sync()` の既定 "sync" がそのまま転送される。
    assert run_calls == [{"reflect": True, "created_by": "admin",
                          "run_id": None, "on_run_id": None, "op": "sync"}]
    assert res["changed"] is True


def test_old_schema_manifest_triggers_one_full_rebuild_then_stabilizes(_world, monkeypatch):
    """旧世代マニフェスト（`schema` キーも `assets` キーも持たない・`{"sidecars": [...]}` のみ）は、
    内容が実態と一致していても「要再生成」として全再構築へ一度だけフォールバックする（新形式の
    マニフェストへ移行するまではsidecarの過不足を判定できないため）。移行後の2回目のsyncは
    安定する（過検知ループにならない）。"""
    dmd = _world["dmd"]
    manifest_path = _ir(dmd) / "a.xlsx.derived.json"
    old_manifest = json_io.read_json(manifest_path, default=None)
    assert "schema" in old_manifest                          # 現行形式であることの前提確認
    json_io.write_text_atomic(manifest_path, json.dumps({"sidecars": old_manifest["sidecars"]}))
    assert refresh.rag_sidecars_missing(_world["wd"], dmd) is True

    run_calls = []

    def _simulated_full_rebuild(world, **kw):
        run_calls.append(kw)
        rep = publish.build_derived(_world["wd"], dmd, row=offline_row("w"))      # run()が実際にやり直す派生生成の中核
        assert not rep.get("error")
        return {"status": "auto_published", "ledger": 0, "flags": []}
    monkeypatch.setattr(full_run, "_run_locked", _simulated_full_rebuild)

    res1 = change_sync.sync("w")
    assert len(run_calls) == 1                                # 1回だけ全再構築
    assert res1["changed"] is True
    new_manifest = json_io.read_json(manifest_path, default=None)
    assert new_manifest.get("schema") == refresh._DERIVED_MANIFEST_SCHEMA_VERSION   # 現行形式で書き直された
    assert refresh.rag_sidecars_missing(_world["wd"], dmd) is False

    res2 = change_sync.sync("w")                                   # 2回目は安定（再度フルリビルドされない）
    assert len(run_calls) == 1
    assert res2["status"] == "unchanged" and res2["changed"] is False


@pytest.fixture
def _clean_failed_docs_w():
    store.clear_failed_docs("w")
    yield
    store.clear_failed_docs("w")


@pytest.mark.parametrize("build_fixture", ["empty_ooxml", "image_only_pdf", "image_only_pdf_ocr_off"])
@pytest.mark.usefixtures("_clean_failed_docs_w")
def test_legitimate_partial_sidecar_case_does_not_trigger_full_rebuild_loop(
        tmp_path, monkeypatch, build_fixture):
    """正当に一部 sidecar が無いケース（空 OOXML の legacy `.md`・image-only PDF）を sidecar 欠落として誤検知しないこと。
    image-only PDF は環境変数 `SHERPA_OCR_ENABLED=0` でないかぎり人向け MD の知らせができる（`0` のときは出ない）。
    2回連続 sync してもフルリビルドが起きないことを固定する（過検知は既定 OFF でも毎 sync の全再取り込みという実害を生むため）。
    """
    wd = tmp_path / "world"
    wd.mkdir()
    dmd = tmp_path / "derived"

    if build_fixture == "empty_ooxml":
        docx_xml = ('<?xml version="1.0"?>'
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:body></w:body></w:document>")
        import zipfile
        with zipfile.ZipFile(wd / "empty.docx", "w") as z:
            z.writestr("word/document.xml", docx_xml)
        rep = publish.build_derived(wd, dmd, row=offline_row("w"))
        assert rep["evidence_ir_failed"] == 0 and rep["rag_failed"] == 0
        assert not (dmd / "empty.docx.md").is_file()
    else:
        from PIL import Image, ImageDraw
        monkeypatch.setenv("SHERPA_MCP_ARMS", "ooxml,pdf_text")
        if build_fixture == "image_only_pdf_ocr_off":
            monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
        image = Image.new("1", (600, 400), 1)
        ImageDraw.Draw(image).rectangle((40, 40, 300, 200), outline=0, width=4)
        image.save(wd / "scan.pdf", "PDF")
        rep = publish.build_derived(wd, dmd, row=offline_row("w"))
        assert rep["evidence_ir_failed"] == 0 and rep["rag_failed"] == 0
        # 変換の出力は環境変数 SHERPA_OCR_ENABLED だけで決まる（`0` のときは知らせの MD を出さず、未設定なら出す）
        assert (dmd / "scan.pdf.md").is_file() is (build_fixture != "image_only_pdf_ocr_off")
        assert refresh.rag_sidecars_missing(wd, dmd) is False

    monkeypatch.setattr(worlds, "world_dir", lambda world: wd)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)
    monkeypatch.setattr(full_run, "world_state", lambda world, **kw: ("sig", {}))
    monkeypatch.setattr(store, "get_world",
                         lambda world: {"last_sig": "sig", "last_manifest": {}, "last_doc_count": 0,
                                        "last_scan_report": text_encoding.stamp_detect_version(corpus_docs.empty_scan_report())})
    monkeypatch.setattr(change_sync, "_derived_stale", lambda world: False)
    # グラフ修復（`check_graph_counts`）も実 Neo4j に触れる——world_id "w" は実 Neo4j に無いため
    # モックしなければ「スタンプ無し」と判定され実際に投入してしまう（本関数のテスト対象外）。
    monkeypatch.setattr(world_neo4j, "check_graph_counts", lambda *a, **kw: None)

    @contextlib.contextmanager
    def _noop_lock(world_id):
        yield
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: False)
    monkeypatch.setattr(full_run, "run", _no_full_run)
    monkeypatch.setattr(full_run, "_run_locked", _no_full_run)

    for _ in range(2):                                    # 2回連続でフルリビルドが起きないことを固定
        res = change_sync.sync("w")
        assert res["status"] == "unchanged" and res["changed"] is False
    # OCR の観測が無いスキャン PDF は、知らせの MD ができる構成（環境変数が `0` でない）なら失敗の一覧に ocr_unavailable で載る（他は載らない）
    assert {r["rel"]: r["reason"] for r in store.list_failed_docs("w")} == (
        {"scan.pdf": "ocr_unavailable"} if build_fixture == "image_only_pdf" else {})


def test_empty_ooxml_evidence_survives_refresh_evidence_ir_across_two_syncs(tmp_path, monkeypatch):
    """空 OOXML（legacy `.md` を持たない正当なケース）の `.evidence.json`/`.rag.md`/
    `.rag_chunks.jsonl` が、`evidence_ir_sig` drift を契機に `refresh_evidence_ir()` が実際に
    走っても削除されず、2回の sync を経ても内容が保持されることを固定する。"""
    import zipfile

    wd = tmp_path / "world"
    wd.mkdir()
    dmd = tmp_path / "derived"
    docx_xml = ('<?xml version="1.0"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body></w:body></w:document>")
    with zipfile.ZipFile(wd / "empty.docx", "w") as z:
        z.writestr("word/document.xml", docx_xml)
    rep = publish.build_derived(wd, dmd, row=offline_row("w"))
    assert rep["evidence_ir_failed"] == 0 and rep["rag_failed"] == 0
    assert not (dmd / "empty.docx.md").is_file()
    assert (_ir(dmd) / "empty.docx.evidence.json").is_file()
    assert (_rag(dmd) / "empty.docx.rag.md").is_file()

    monkeypatch.setattr(worlds, "world_dir", lambda world: wd)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)
    monkeypatch.setattr(full_run, "world_state", lambda world, **kw: ("sig", {}))
    monkeypatch.setattr(store, "get_world",
                         lambda world: {"last_sig": "sig", "last_manifest": {}, "last_doc_count": 0,
                                        "last_scan_report": text_encoding.stamp_detect_version(corpus_docs.empty_scan_report())})
    monkeypatch.setattr(change_sync, "_derived_stale", lambda world: False)
    # グラフ修復（`check_graph_counts`）も実 Neo4j に触れる——world_id "w" は実 Neo4j に無いため
    # モックしなければ「スタンプ無し」と判定され実際に投入してしまう（本関数のテスト対象外）。
    monkeypatch.setattr(world_neo4j, "check_graph_counts", lambda *a, **kw: None)
    # evidence drift の軽量再生成も `_reflect_graph_after_rag_rewrite` 経由で `world_neo4j.load_world`
    # へ実 Neo4j 接続する（Codex RV 2巡目是正・sweep で検出・§ _apply_world_monkeypatches 参照）。
    monkeypatch.setattr(world_neo4j, "load_world", lambda nodes, edges, world, uri, user, pw, **_kw: (len(nodes), len(edges)))

    @contextlib.contextmanager
    def _noop_lock(world_id):
        yield
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    # 本ファイルの docstring が明言する「実 ES には接続しない」前提を保つ（§ _apply_world_monkeypatches 参照）。
    monkeypatch.setattr(build, "index_world",
                        lambda world, content_sig=None, **kw: {"available": True, "indexed": 1, "chunks": 1})
    monkeypatch.setattr(missing_vectors, "fill_missing_vectors",
                        lambda world, settings=None, **kw: {"available": True, "filled": 0, "missing": 0})
    # `index_world` を短絡しても bulk 成功後の `confirm_human_md_meta` は `_req` で実 ES へ
    # GET/PUT する別経路——通信の境界自体をフェイクへ差し替える（Codex RV 是正・
    # `_fake_es_meta_req` docstring 参照）。
    req_calls: list = []
    monkeypatch.setattr(es_base, "_req", _fake_es_meta_req(req_calls))
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: False)
    monkeypatch.setattr(full_run, "run", _no_full_run)
    monkeypatch.setattr(full_run, "_run_locked", _no_full_run)

    _force_evidence_ir_drift(dmd)
    assert sigs.evidence_ir_sig_drift(dmd) is True

    for _ in range(2):                                    # 1回目でrefresh_evidence_irが走り、
        res = change_sync.sync("w")                            # 2回目はdrift解消済みでno-opになる
        assert res["status"] == "unchanged" and res["changed"] is False
        assert not (dmd / "empty.docx.md").is_file()               # legacy MDは相変わらず正当に無い
        assert (_ir(dmd) / "empty.docx.evidence.json").is_file()        # 削除されていない
        assert (_rag(dmd) / "empty.docx.rag.md").is_file()
        assert (_rag(dmd) / "empty.docx.rag_chunks.jsonl").is_file()
    assert sigs.evidence_ir_sig_drift(dmd) is False   # 1回目のrefreshで解消済み
    # 実 ES へは一切通信していない（1回目の sync だけが confirm_human_md_meta まで到達し、
    # フェイクの GET/PUT で完結した——drift 解消済みの2回目は ES 自体に触れない）。
    mapping_path = f"/{es_base._index('w')}/_mapping"
    # 各 sync の ES に届くかの確かめ（GET /）と、最後の `read_ingest_no`（索引の取り込み番号の読み出し）が GET を 1 回ずつ足す
    assert req_calls == [("GET", mapping_path), ("PUT", mapping_path), ("GET", "/"), ("GET", mapping_path),
                         ("GET", "/"), ("GET", mapping_path)]


def _value_text(value) -> str:
    return base._value_text(value)


def test_render_covers_all_evidence_ir_values(tmp_path):
    """Evidence IR の値付き element が citation されること・値が chunk body に実在することを
    ID一致だけでなく本文レベルでも検証する。"""
    _, dmd = _build_world(tmp_path)
    ir = IR.from_json_str(json_io.read_text_maybe_gzip(_ir(dmd) / "a.xlsx.evidence.json"))
    chunks = [json.loads(line) for line in
              json_io.read_text_maybe_gzip(_rag(dmd) / "a.xlsx.rag_chunks.jsonl").splitlines()]

    cited_ids = {citation["evidence_id"] for chunk in chunks for citation in chunk["citations"]}
    value_element_ids = {el.element_id for el in ir.elements if _value_text(el.value)}
    assert value_element_ids <= cited_ids            # (i) citation coverage（片方向の包含）

    body_all = "\n".join(chunk["body"] for chunk in chunks)
    for element in ir.elements:
        value = _value_text(element.value)
        if value:
            assert value in body_all                 # (ii) body の値保持（IDの一致だけでは検出できない欠落を防ぐ）


def test_render_value_lands_in_specific_chunk_with_expected_source_line(tmp_path):
    """値がどこかの chunk に存在するだけでなく、**特定の1chunk**の body に、期待どおりの
    出所行（D1・rag.md のアンカー間本文の `出所: ...` 行）付きで載っていることを位置レベルで確認する。
    索引本文は jsonl の`search_text`ではなくrag.mdのアンカーから取る（`es.rag_chunks._parse_rag_md_chunks`）。"""
    _, dmd = _build_world(tmp_path)
    chunks = [json.loads(line) for line in
              json_io.read_text_maybe_gzip(_rag(dmd) / "a.xlsx.rag_chunks.jsonl").splitlines()]
    assert all("search_text" not in c for c in chunks)   # D1: jsonlはもう索引本文を持たない
    rag_md_bodies, anchor_reason = rag_chunks._parse_rag_md_chunks(
        (_rag(dmd) / "a.xlsx.rag.md").read_text(encoding="utf-8"))
    assert anchor_reason is None

    record_chunks = [c for c in chunks if c["content_type"] in ("table_record", "coordinate_record")]
    target = [c for c in record_chunks if "内容: サンプル内容" in c["body"]]
    assert len(target) == 1                          # 値はちょうど1つのchunkにだけ存在する
    chunk = target[0]
    assert "No: 1" in chunk["body"]                   # 同じレコードの他フィールドも同居している（bodyは「」無し）
    anchor_body = rag_md_bodies[chunk["chunk_id"]]
    assert "内容: 「サンプル内容」" in anchor_body       # rag.md側は値を「」で囲む形
    # 出所行（record-level）が正しい形で載っている（アンカー直後は`### key`見出しが先頭に来るため
    # startswithではなく含有を見る＝D1でアンカーは見出しの前・レコード内容の前に置く設計）。
    assert "出所: 原本「a.xlsx」 / シート「明細」 / No「1」" in anchor_body

    other_chunks = [c for c in chunks if c is not chunk]
    assert all("サンプル内容" not in c["body"] for c in other_chunks)   # 他chunkへの重複混入が無い
