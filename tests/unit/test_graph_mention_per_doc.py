"""文書単位の言及の差し替え（`world_graph.doc_mentions` と控え `graph_doc_mentions`）が、全体の組み直しと同じグラフになることの性質の試験。

期のある資料フォルダ（fixtures/corpus/period-proj の写し）に、資料（xlsx と検索用の MD）・別のトップフォルダの同名・登録フォルダ直下・秘匿名・
アーカイブの中・言及の上限（200 本）を超える定義を足し、乱数で選んだ文書の検索用の MD を書き換える（OCR の反映と同じ変化）。
全体の組立（書き換えの前）に文書単位の差し替えを当てたものと、書き換えの後の全体の組立とで、ノード（cid と属性）と線（src・type・dst・属性・根拠）が同じことを確かめる。
差し替えの当て方は Neo4j の 1 トランザクション（`world_neo4j_mention._swap`）と同じ: その文書からの言及の線を消す → 新しいノードと線を足す → 線の無くなった Document を消す。
名前は架空。
"""
from __future__ import annotations

import random
import shutil
from pathlib import Path

import openpyxl
import pytest

import _graph_golden as gg
from sherpa import build_marks, worlds
from sherpa.ingest import graph_doc_mentions, resolve_settings, world_graph, world_neo4j
from sherpa.ingest.analyzers import registry
from sherpa.ingest.analyzers._base import Analyzer, DefItem, DefResult, RefResult

W = "mention_per_doc"
GEN = [f"GEN{i:03d}" for i in range(230)]
JAVA = ["Order", "Slot", "Report", "Settle", "Fee", "Ledger", "Rate", "Util", "Common", "Money", "Print", "Fmt"]
DOCS = ("注文管理/改修/3期/設計.xlsx", "注文管理/改修/2期/ソース/説明.xlsx", "注文管理/本番資料/仕様.xlsx", "帳票/改修/改良版/帳票設計.xlsx", "帳票/共通/説明.xlsx",
        "一覧.xlsx", "注文管理/credentials.xlsx")
IN_ARCHIVE = "注文管理/資料.zip/中の資料.xlsx"


class _GenAnalyzer(Analyzer):
    """`.fk` の定義を 1 つだけ返す最小の解析器（言及の上限を超える数の定義を作る）。"""

    name = "fake_gen"
    extensions = frozenset({".fk"})
    doctype = "fake"

    def collect_defs(self, text, rel_path):
        return DefResult(primary=DefItem(label="Module", name=text.strip()))

    def extract_refs(self, text, rel_path):
        return RefResult()


def _book(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    wb.active["A1"] = "架空の資料"
    wb.save(path)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """期のある資料フォルダの写しと、資料・定義を足したもの。`(資料フォルダ, 文書の (原本, rel) の表)`。"""
    src = tmp_path / "src"
    shutil.copytree(gg.CORPUS / "period-proj", src)
    (src / "帳票/共通").mkdir(parents=True)
    (src / "帳票/共通/Money.java").write_text("package app;\n\npublic class Money {\n}\n", encoding="utf-8")
    (src / "RootDef.fk").write_text("ROOTNAME\n", encoding="utf-8")
    for i, name in enumerate(GEN):
        p = src / f"注文管理/本番資料/gen/g{i:03d}.fk"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name + "\n", encoding="utf-8")
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(registry, "_ANALYZERS", registry._ANALYZERS + (_GenAnalyzer(),))
    monkeypatch.setattr(resolve_settings, "load", lambda world_id, conn=None: {})
    monkeypatch.setattr(build_marks, "load", lambda world: {})
    entries = {}
    for rel in DOCS:
        _book(src / rel)
        entries[rel] = (src / rel, rel)
    archived = worlds.archives_dir(W) / IN_ARCHIVE
    _book(archived)
    entries[IN_ARCHIVE] = (archived, IN_ARCHIVE)
    return src, entries


def _write_rag(rel: str, text: str) -> None:
    p = worlds.derived_rag_dir(W) / (rel + ".rag.md")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _text(rng: random.Random, kind: str) -> str:
    """検索用の MD の本文。`none`＝名前を含まない・`all`＝言及の上限を超える数の名前・`some`＝乱数で選んだ名前。見出しと同じ名前の繰り返しを混ぜる。"""
    if kind == "none":
        return "# 概要\n\n名前の出てこない架空の説明。\n"
    names = (JAVA + GEN + ["ROOTNAME"]) if kind == "all" else rng.sample(JAVA + GEN[:20] + ["ROOTNAME", "Unknown"], rng.randint(1, 12))
    lines = []
    for i, name in enumerate(names):
        if i % 5 == 0:
            lines.append(f"## 節 {i}")
        lines.append(f"{name} を使う。{rng.choice(names)} と {name} も。")
    return "\n".join(lines) + "\n"


def _build(src: Path) -> tuple:
    return world_graph.build_world(src, W)


def _apply(graph: tuple, rels: list, nodes: list, edges: list) -> tuple:
    """全体のグラフ `graph` に、文書 `rels` の言及の差し替えを当てる（`world_neo4j_mention._swap` と同じ手順）。"""
    old_nodes, old_edges, _flags = graph
    cids = {world_graph._document_cid(W, rel) for rel in rels}
    kept = [e for e in old_edges if not (e["src"] in cids and e["type"] == "DOCUMENTS" and e.get("via") == "mention")]
    out_edges = kept + edges
    by_cid = {n["cid"]: n for n in old_nodes}
    for n in nodes:
        by_cid[n["cid"]] = n
    has_out = {e["src"] for e in out_edges if e["type"] == "DOCUMENTS"}
    for cid in cids:
        if cid in by_cid and by_cid[cid]["label"] == "Document" and cid not in has_out:
            del by_cid[cid]
    return list(by_cid.values()), out_edges


def _same(left: tuple, right: tuple, src: Path) -> None:
    a = gg.normalize(left[0], left[1], [], src)
    b = gg.normalize(right[0], right[1], [], src)
    assert a["nodes"] == b["nodes"]
    assert a["edges"] == b["edges"]


@pytest.mark.parametrize("seed", range(4))
def test_per_document_swap_equals_the_whole_rebuild(world, seed):
    """乱数で選んだ文書の検索用の MD を書き換えたとき、書き換えの前の全体に文書単位の差し替えを当てたものが、書き換えの後の全体の組立と同じ。
    初めての言及・言及が無くなる・上限 200 本・同じトップフォルダの中の同名（張らない）・別のトップフォルダの同名・期のフォルダ・秘匿名・アーカイブの中を含む。"""
    src, entries = world
    rng = random.Random(seed)
    first = {rel: _text(rng, "some") for rel in entries}
    first["注文管理/本番資料/仕様.xlsx"] = _text(rng, "none")              # 初めての言及になる文書
    first["注文管理/改修/3期/設計.xlsx"] = _text(rng, "all")              # 言及が無くなる文書（期の中・上限を超えていた）
    for rel, text in first.items():
        _write_rag(rel, text)
    with world_graph.mention_capture() as box:
        before = _build(src)
    graph_doc_mentions.save(W, "g0", box[0])

    forced = {"注文管理/本番資料/仕様.xlsx": "all", "注文管理/改修/3期/設計.xlsx": "none", "注文管理/改修/2期/ソース/説明.xlsx": "all",
              "注文管理/credentials.xlsx": "all", IN_ARCHIVE: "some"}
    changed = sorted(set(rng.sample(sorted(entries), rng.randint(1, len(entries)))) | set(forced))
    for rel in changed:
        _write_rag(rel, _text(rng, forced.get(rel) or rng.choice(["none", "some", "all"])))
    after = _build(src)

    nodes, edges = world_graph.doc_mentions(src, W, [entries[rel] for rel in changed],
                                            lambda top: graph_doc_mentions.load_top(W, "g0", top))
    _same(_apply(before, changed, nodes, edges), after, src)


def test_the_cases_the_swap_must_cover_actually_occur(world):
    """性質の試験が確かめたい場合（期の印・上限・別のトップフォルダの同名・同じトップフォルダの同名は張らない・秘匿名は張らない・アーカイブの中・直下）が、仕込みで本当に起きている。"""
    src, entries = world
    for rel in entries:
        _write_rag(rel, _text(random.Random(0), "all"))
    nodes, edges, flags = _build(src)
    docs = {n["path"]: n for n in nodes if n["label"] == "Document"}
    by_doc: dict = {}
    for e in edges:
        if e.get("via") == "mention":
            by_doc.setdefault(e["doc"], set()).add(e["dst"])
    assert docs["注文管理/改修/3期/設計.xlsx"]["period"] == "3期" and docs["注文管理/改修/2期/ソース/説明.xlsx"]["period"] == "2期"
    assert len(by_doc["注文管理/本番資料/仕様.xlsx"]) == world_graph.mention_max_per_doc()
    assert [f for f in flags if f["reason"] == "mention_overflow" and f["doc"] == "注文管理/本番資料/仕様.xlsx" and f["count"] > 0]
    assert any(d.endswith("帳票/共通/Money.java#Money") for d in by_doc["帳票/共通/説明.xlsx"])
    assert any(d.endswith("本番資料/app/Money.java#Money") for d in by_doc["注文管理/本番資料/仕様.xlsx"])
    assert not any(d.endswith("#Fee") or d.endswith("#Common") for ds in by_doc.values() for d in ds)
    assert "注文管理/credentials.xlsx" not in by_doc and "注文管理/credentials.xlsx" not in docs
    assert by_doc[IN_ARCHIVE] and by_doc["一覧.xlsx"] == {world_graph._cid("Module", W, "RootDef.fk", "ROOTNAME")}


def test_index_is_tied_to_its_generation_and_stamp(world, monkeypatch):
    """控えは保存した世代でだけ使え、版や設定の印が変われば使えない。ほかの世代の控えは保存の後に消える（公開中の世代のものは残す）。"""
    src, _entries = world
    with world_graph.mention_capture() as box:
        _build(src)
    graph_doc_mentions.save(W, "g1", box[0])
    graph_doc_mentions.save(W, "g2", box[0], keep=["g1"])
    graph_doc_mentions.save(W, "g3", box[0], keep=["g2"])

    assert graph_doc_mentions.check(W, "g3") is None and graph_doc_mentions.check(W, "g2") is None
    assert graph_doc_mentions.check(W, "g1") == "index_missing"
    assert graph_doc_mentions.check(W, None) == "graph_missing"
    assert graph_doc_mentions.load_top(W, "g3", "注文管理")["names"]["Order"]
    monkeypatch.setattr(build_marks, "load", lambda world: {"注文管理/build.xml": "read"})
    assert graph_doc_mentions.check(W, "g3") == "index_stale"
    monkeypatch.setattr(build_marks, "load", lambda world: {})
    monkeypatch.setattr(resolve_settings, "load", lambda world_id, conn=None: {"copy_paths": ["注文管理/copy"]})
    assert graph_doc_mentions.check(W, "g3") == "index_stale"
    monkeypatch.setattr(resolve_settings, "load", lambda world_id, conn=None: {})
    monkeypatch.setattr(world_neo4j, "GRAPH_SCHEMA_ERA", "other")
    assert graph_doc_mentions.check(W, "g3") == "index_stale"


def test_index_saved_without_a_build_is_not_used_and_an_unreadable_top_refuses(world):
    """組んでいない（控えの入れ物が空）なら保存しない。控えにあるトップフォルダが読めなければ差し替えを断る。"""
    src, _entries = world
    assert graph_doc_mentions.saver(W, None) is None
    with world_graph.mention_capture() as box:
        _build(src)
    graph_doc_mentions.save(W, "g1", box[0])
    head = worlds.derived_dir(W) / "graph_mentions" / "g1"
    for p in (head / "tops").iterdir():
        p.write_text("{", encoding="utf-8")
    with pytest.raises(graph_doc_mentions.IndexUnusable):
        graph_doc_mentions.load_top(W, "g1", "注文管理")
    assert graph_doc_mentions.load_top(W, "g1", "無いトップフォルダ") is None
