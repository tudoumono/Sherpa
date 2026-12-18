"""公開中の保存世代の中で文書の言及だけを差し替える 1 トランザクション（`world_neo4j_mention._swap`）の手順の単体試験。

Neo4j のトランザクションは、問い合わせの種類を文字列で見分けて決まった値を返す手元の偽物にする（書いたものは記録するだけ）。
Cypher そのものの正しさは結合試験（tests/integration/test_graph_mention_per_doc_neo4j.py）が本物の Neo4j で確かめる。
"""
from __future__ import annotations

import contextlib

import pytest
from tests._replace_row import offline_row

from sherpa.ingest import world_neo4j, world_neo4j_mention
from sherpa.store import replace_rows


class _Result:
    def __init__(self, row):
        self.row = row

    def single(self):
        return self.row


class _Tx:
    def __init__(self, meta, *, before=1, after=1, dropped=2, made=None):
        self.meta, self.before, self.after, self.dropped, self.made = meta, before, after, dropped, made
        self.writes: list = []
        self._counted = 0

    def run(self, q, **p):
        if "RETURN m.active_generation AS g" in q:
            return _Result(self.meta)
        if "DELETE r RETURN count(r)" in q:
            self.writes.append("drop_edges")
            return _Result({"c": self.dropped})
        if "RETURN count(d) AS c" in q:
            self._counted += 1
            return _Result({"c": self.before if self._counted == 1 else self.after})
        if "MERGE (x:Entity" in q:
            self.writes.append(("nodes", [r["cid"] for r in p["rows"]], {r["generation"] for r in p["rows"]}))
            return _Result(None)
        if "MERGE (a)-[r:`DOCUMENTS`]" in q:
            self.writes.append(("edges", len(p["rows"])))
            return _Result({"c": len(p["rows"]) if self.made is None else self.made})
        if "DETACH DELETE d" in q:
            self.writes.append("drop_docs")
            return _Result(None)
        if "SET m.node_count" in q:
            self.writes.append(("meta", p))
            return _Result(None)
        raise AssertionError(q)


NODE = {"cid": "document:w:a/x.xlsx", "label": "Document", "name": "a/x.xlsx", "world_id": "w", "path": "a/x.xlsx",
        "top_scope": "a", "status": "active"}
EDGE = {"type": "DOCUMENTS", "src": NODE["cid"], "dst": "module:w:a/p.cbl#PGM1", "doc": "a/x.xlsx", "line": 0,
        "status": "active", "via": "mention", "sources": [{"via": "mention", "doc_id": "a/x.xlsx"}]}


def _meta(gen="g1", era=None):
    return {"g": gen, "era": era or world_neo4j.GRAPH_SCHEMA_ERA, "nc": 10, "ec": 20}


def test_swap_writes_into_the_active_generation_and_fixes_the_counts():
    """公開中の世代へ書き、件数は（前の件数 − 消した線 ＋ 書けた線・Document の増減）にし、世代の印を変え、行の番号と設定の値を書く。"""
    tx = _Tx(_meta(), before=1, after=1, dropped=3)
    row = offline_row("w")

    nc, ec = world_neo4j_mention._swap(tx, "w", "g1", [NODE["cid"]], [NODE], [EDGE], row)

    assert (nc, ec) == (10, 20 - 3 + 1)
    assert tx.writes[:3] == ["drop_edges", ("nodes", [NODE["cid"]], {"g1"}), ("edges", 1)]
    meta = tx.writes[-1][1]
    assert meta["nc"] == 10 and meta["ec"] == 18 and meta["rev"].startswith("g1.") and meta["rev"] != "g1"
    assert meta["no"] == row.ingest_no and meta["ssig"] == replace_rows.settings_sig(row, "graph")


def test_swap_counts_documents_that_appear_or_disappear():
    tx = _Tx(_meta(), before=1, after=0, dropped=4)
    assert world_neo4j_mention._swap(tx, "w", "g1", [NODE["cid"]], [], [], offline_row("w")) == (9, 16)


@pytest.mark.parametrize("meta", [None, _meta("g2"), _meta(era="old"), {**_meta(), "nc": None}])
def test_swap_refuses_before_writing_when_the_active_generation_is_not_the_index_generation(meta):
    """メタが無い・公開中の世代が控えと違う・保存形式が違う・件数の印が無ければ、何も書かずに断る。"""
    tx = _Tx(meta)
    with pytest.raises(world_neo4j_mention.MentionGraphStale):
        world_neo4j_mention._swap(tx, "w", "g1", [NODE["cid"]], [NODE], [EDGE], offline_row("w"))
    assert tx.writes == []


def test_swap_is_cancelled_when_a_mentioned_node_is_missing_from_the_active_generation():
    """言及の先のノードが公開中の世代に無く線を書けなかったら、件数とメタを直さずに断る（トランザクションごと取り消される）。"""
    tx = _Tx(_meta(), made=0)
    with pytest.raises(world_neo4j_mention.MentionGraphStale):
        world_neo4j_mention._swap(tx, "w", "g1", [NODE["cid"]], [NODE], [EDGE], offline_row("w"))
    assert not [w for w in tx.writes if isinstance(w, tuple) and w[0] == "meta"]


def _doc(i: int, n_edges: int) -> tuple:
    rel = f"a/d{i}.xlsx"
    node = {**NODE, "cid": f"document:w:{rel}", "name": rel, "path": rel}
    edges = [{**EDGE, "src": node["cid"], "dst": f"module:w:a/p{j}.cbl#P{j}", "doc": rel} for j in range(n_edges)]
    return rel, node, edges


class _Driver:
    def session(self):
        return contextlib.nullcontext(object())

    def close(self):
        pass


def test_many_documents_are_swapped_in_parts_that_stay_within_the_batch_rows(monkeypatch):
    """書き換えた文書が多くても、1 回のトランザクションで触る行の見込みが `_NEO4J_BATCH_ROWS` を超えないように小分けにし、
    回ごとに公開中の世代を確かめて件数を増減で直す（全体の組み直しの小分けの書き込みと同じ上限）。"""
    import neo4j
    monkeypatch.setattr(world_neo4j, "_NEO4J_BATCH_ROWS", 500)
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", lambda *a, **k: _Driver())
    meta, txs = _meta(), []

    def _write(session, apply):
        tx = _Tx(dict(meta), before=1, after=1, dropped=0)
        out = apply(tx)
        txs.append(tx)
        meta.update(nc=out[0], ec=out[1])
        return out
    monkeypatch.setattr(world_neo4j, "_write_world", _write)
    docs = [_doc(i, 150) for i in range(6)]

    counts = world_neo4j_mention.swap_doc_mentions("w", "g1", [d[0] for d in docs], [d[1] for d in docs],
                                                   [e for d in docs for e in d[2]], row=offline_row("w"))

    assert len(txs) == 6
    assert all(sum(w[1] for w in tx.writes if isinstance(w, tuple) and w[0] == "edges") <= 500 for tx in txs)
    assert counts == (10, 20 + 6 * 150)


def test_chunks_keep_a_document_whole_and_keep_the_order(monkeypatch):
    monkeypatch.setattr(world_neo4j, "_NEO4J_BATCH_ROWS", 500)
    docs = [_doc(0, 10), _doc(1, 600), _doc(2, 10), _doc(3, 10)]

    parts = world_neo4j_mention.chunks([d[0] for d in docs], [d[1] for d in docs], [e for d in docs for e in d[2]])

    assert [p[0] for p in parts] == [["a/d0.xlsx"], ["a/d1.xlsx"], ["a/d2.xlsx", "a/d3.xlsx"]]
    assert [len(p[2]) for p in parts] == [10, 600, 20]
