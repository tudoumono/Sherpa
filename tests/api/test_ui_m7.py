"""画面 受け入れ（鏡モデル）: 抽出プレビュー API ＋ 静的UI 配信。preview は world グラフ由来＝Neo4j 不要。"""
from __future__ import annotations

import pytest
from _world_setup import SPEC, TAXCALC

from sherpa import preview_service
from sherpa.preview_service import build_preview, build_preview_graph

V = "v1"


@pytest.fixture(autouse=True)
def _compat_mode(monkeypatch):
    """このファイルはログインせず直接叩く前提（compat モード）。"""
    monkeypatch.setenv("SHERPA_AUTH_DISABLED", "1")


@pytest.fixture
def _completed(monkeypatch):
    """取り込みが一度完了した資料フォルダとして扱う（世代の記録 `last_sig` あり・実行中の run なし）。"""
    monkeypatch.setattr(preview_service, "_current_world_status",
                        lambda world, **kw: {"sig": "sig-done", "synced_at": "t0", "root_path": None})
    preview_service._GRAPH_VIEW_CACHE.clear()


def test_preview_extraction_structure(_completed):
    """S3（2026-09-04-グラフのソース正典化.md §4・K9-K11）: 意味層フル抽出・REALIZES 橋・名寄せ
    （merges）は撤去済み——entities/relations は骨格（Pass1/Pass2）＋言及エッジ（Pass3）のみ。
    K12: entities_llm/entities_both 等は撤去済み（全件 static のため無意味）。
    要素・関係は画面を開いたときの `build_preview` ではなく `build_preview_graph` が返す。"""
    assert build_preview(V)["entities"] == []
    pv = build_preview_graph(V)
    assert "merges" not in pv
    ents = {(e["name"], e["label"]) for e in pv["entities"]}
    assert ("TAX-RATE", "DataItem") in ents
    assert ("TAXCALC", "Module") in ents
    rel_types = {r["type"] for r in pv["relations"]}
    assert rel_types <= {"COPIES", "CONTAINS", "INVOKES", "ACCESSES", "DOCUMENTS", "FLOWS_TO"}
    assert {"COPIES", "CONTAINS", "INVOKES"} <= rel_types
    # 骨格＋言及のみ＝供給源を失った status（deprecated/hidden_candidate）はもう作られない。
    assert pv["counts"]["deprecated"] == 0 and pv["counts"]["hidden"] == 0
    assert pv["counts"]["entities"] > 0
    assert pv["counts"]["relations"] > 0


def test_preview_documents_path_based():
    """文書一覧は doc_id＝rel_path・ソース枝/Office枝が並ぶ（鏡＝フォルダ木）。"""
    docs = {d["name"]: d for d in build_preview(V)["documents"]}
    assert TAXCALC in docs and docs[TAXCALC]["branch"] == "source"
    assert SPEC in docs and docs[SPEC]["branch"] == "office"
    assert docs[TAXCALC]["top_scope"] == "4期" and docs[TAXCALC]["state"] == "ready"


def test_preview_endpoint_and_ui_served():
    from fastapi.testclient import TestClient
    from sherpa.api import app
    c = TestClient(app)
    pv = c.get("/ingest/preview", params={"world": V})
    assert pv.status_code == 200 and {"counts", "entities", "relations", "documents"} <= pv.json().keys()
    assert pv.json()["entities"] == [] and pv.json()["relations"] == []   # 要素・関係は /ingest/preview/graph
    assert "merges" not in pv.json()   # S3・K9-K11: 名寄せ（REALIZES 由来）は撤去済み
    graph = c.get("/ingest/preview/graph", params={"world": V})
    assert graph.status_code == 200 and {"counts", "entities", "relations", "issues", "graph_note"} <= graph.json().keys()
    for page in ("chat.html", "chat.js", "ingest.html", "ingest.js", "app.css"):
        r = c.get(f"/ui/{page}")
        assert r.status_code == 200, f"/ui/{page} -> {r.status_code}"
    assert "Slouch" in c.get("/ui/chat.html").text


def test_ui_static_cache_control_no_cache():
    """S3: /ui 配信の Cache-Control（実ユーザー再報告「保存バーが見えない」＝旧アセット固着対策）。

    html/css/js は毎回サーバへ確認させる（no-cache＝ETag 等での再検証は残るので 304 で軽い）。
    フォントは自己ホストせず固定スタック（fonts.css）で指定するため woff2 は配信しない。
    """
    from fastapi.testclient import TestClient
    from sherpa.api import app
    c = TestClient(app)
    for page in ("settings.html", "workspace.js", "chat.js", "app.css", "fonts.css"):
        r = c.get(f"/ui/{page}")
        assert r.status_code == 200 and r.headers.get("cache-control") == "no-cache", page


def test_worlds_and_root():
    from fastapi.testclient import TestClient
    from sherpa.api import app
    c = TestClient(app)
    assert "v1" in c.get("/world-options").json()["worlds"]
    root = c.get("/", follow_redirects=False)
    assert root.status_code in (307, 308) and root.headers["location"] == "/ui/home.html"

