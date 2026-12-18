"""別名の切り替えと古い索引の削除を繰り返す間も、1 回の検索のまとまりに新旧の結果が混ざらないことを実 ES で確かめる。
ES に到達できなければ SKIP。作った索引と別名は終わりに消す。名前は架空。
"""
from __future__ import annotations

import json
import threading

import pytest

from sherpa.es import base, indices, reading, search
from sherpa import scope_sel

WORLD = "reading-swap-check"
_QUERIES = 300


def _bulk_doc(name: str, gen: int) -> None:
    doc = {"doc_id": "d.md", "line": 1, "text": "共通語 の本文", "chunk_id": f"c-{gen}", "parent_id": "p"}
    base._req("POST", f"/{name}/_bulk?refresh=true",
            json.dumps({"index": {"_id": "1"}}) + "\n" + json.dumps(doc, ensure_ascii=False) + "\n", ndjson=True)


def _cleanup(alias: str) -> None:
    try:
        rows = base._req("GET", f"/_cat/indices/{alias}*?format=json&h=index&expand_wildcards=all")
    except Exception:
        rows = []
    for r in rows:
        try:
            base._req("DELETE", f"/{r['index']}")
        except Exception:
            pass


@pytest.fixture
def swap_world():
    if not base.available():
        pytest.skip("ES 未起動")
    from _world_registry import register_test_world
    register_test_world(WORLD)
    alias = base._index(WORLD)
    _cleanup(alias)
    first = f"{alias}-g{1:013d}"
    base._req("PUT", f"/{first}", indices._mapping(None, "kuromoji"))
    _bulk_doc(first, 1)
    base._req("POST", "/_aliases", {"actions": [{"add": {"index": first, "alias": alias}}]})
    state = {"stop": False, "gen": 1, "cur": first, "swaps": 0}

    def swapper():
        while not state["stop"]:
            gen = state["gen"] + 1
            name = f"{alias}-g{gen:013d}"
            try:
                base._req("PUT", f"/{name}", indices._mapping(None, "kuromoji"))
                _bulk_doc(name, gen)
                base._req("POST", "/_aliases", {"actions": [{"remove": {"index": state["cur"], "alias": alias}},
                                                          {"add": {"index": name, "alias": alias}}]})
                old, state["cur"], state["gen"] = state["cur"], name, gen
                base._req("DELETE", f"/{old}")
                state["swaps"] += 1
            except Exception:
                state["stop"] = True

    t = threading.Thread(target=swapper, daemon=True)
    yield WORLD, state, t
    state["stop"] = True
    t.join(timeout=10)
    _cleanup(alias)


def test_one_index_group_never_mixes_old_and_new_results(swap_world):
    world, state, t = swap_world
    t.start()
    mixed = 0
    for _ in range(_QUERIES):
        def group():
            hits, _reason = search.search(world, "共通語", k=5, vector=False, scope_paths=scope_sel.ALL)
            return hits, search.chunk_ids_for_parent(world, "d.md", ["p"])

        hits, ids = reading.one_index(world, group)
        got = {h.get("chunk_id") for h in hits} | set(ids)
        mixed += len(got) > 1
    state["stop"] = True
    t.join(timeout=10)
    assert state["swaps"] > 0 and mixed == 0

