"""1 回の検索のまとまりが 1 つの物理索引だけへ要求を送ること（`sherpa/es/reading.py`）。偽の ES は `_es_golden.FakeEs`。名前は架空。"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from unittest import mock

import pytest

import _es_golden as eg
from sherpa import embeddings, path_rules; from sherpa.es import base as es_base, search, reading
from sherpa import scope_sel

pytestmark = pytest.mark.unit

WORLD = "reading_demo"


class SwapEs(eg.FakeEs):
    """検索の応答に、答えた物理索引の名前を `doc_id` として入れる。`script[n]` は n 番目の検索の要求を答える前に走らせる（別名の切り替えなど）。"""

    def __init__(self):
        super().__init__()
        self.script: dict = {}
        self.search_paths: list[str] = []
        self.knn_error: int | None = None
        self.alias_error = False

    def _answer(self, method, path, body):
        base = path.split("?")[0]
        if method == "GET" and base.startswith("/_alias/") and self.alias_error:
            raise urllib.error.HTTPError(path, 500, "boom", {}, None)
        if not (method == "POST" and base.endswith("/_search")):
            return super()._answer(method, path, body)
        self.search_paths.append(base)
        n = len(self.search_paths)
        if n in self.script:
            self.script[n]()
        name = base[1:-len("/_search")]
        idx = name if name in self.indices else self.aliases.get(name)
        if idx is None:
            raise urllib.error.HTTPError(path, 404, "nf", {}, None)
        text = json.dumps(body)
        knn = '"knn"' in text
        if knn and self.knn_error:
            raise urllib.error.HTTPError(path, self.knn_error, "boom", {}, None)
        ids = ["k1"] if knn else (body["query"]["bool"]["filter"][0]["ids"]["values"] if '"ids"' in text else ["b1", "b2"])
        return {"hits": {"hits": [{"_id": i, "_score": 1.0,
                                   "_source": {"doc_id": idx, "line": 1, "text": "t", "ext": ".md"}} for i in ids]}}


@pytest.fixture
def es(monkeypatch):
    fake = SwapEs()
    alias = es_base._index(WORLD)
    for gen in ("g000001", "g000002", "g000003"):
        fake.indices[f"{alias}-{gen}"] = {"meta": {"embed_provider": "golden", "embed_model": "golden-8", "dim": 8,
                                                    "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID,
                                                    "quant": embeddings.ES_VECTOR_QUANT}, "docs": {}}
    fake.aliases[alias] = f"{alias}-g000001"
    fake.alias = alias
    with mock.patch.dict(os.environ, {"ES_URL": eg.ES_BASE, "SHERPA_USE_FIXTURES": "1"}), \
            mock.patch.object(urllib.request, "urlopen", fake.urlopen), \
            mock.patch.object(embeddings, "cfg", lambda settings=None, **kw: dict(eg.EC)), \
            mock.patch.object(embeddings, "embed", eg.fake_embed), \
            mock.patch("sherpa.store.get_system_settings", lambda *a, **k: {}):
        monkeypatch.delenv(path_rules.ENV_KEY, raising=False)
        yield fake
    assert fake.stray == []


def _phys(fake, gen):
    return f"{fake.alias}-g00000{gen}"


def _docs(hits):
    return {h["doc_id"] for h in hits}


def _swap(fake, to, drop=None):
    def run():
        fake.aliases[fake.alias] = _phys(fake, to)
        if drop:
            fake.indices.pop(_phys(fake, drop), None)
    return run


def test_alias_moved_midway_but_old_index_remains_stays_on_old_index(es):
    es.script[2] = _swap(es, 2)                       # BM25 の後・kNN の前
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason is None and _docs(hits) == {_phys(es, 1)}
    assert {p.split("/")[1] for p in es.search_paths} == {_phys(es, 1)} and len(es.search_paths) == 3


def test_old_index_dropped_midway_reruns_once_on_the_new_index(es):
    es.script[2] = _swap(es, 2, drop=1)
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason is None and _docs(hits) == {_phys(es, 2)}
    assert [p.split("/")[1] for p in es.search_paths] == [_phys(es, 1)] * 2 + [_phys(es, 2)] * 3


def _legacy(fake):
    """別名と同じ名前の実の索引だけがある形（別名なし）にする。"""
    fake.indices[fake.alias] = dict(fake.indices[_phys(fake, 1)])
    del fake.aliases[fake.alias]


def _migrate(fake, to):
    def run():
        del fake.indices[fake.alias]
        fake.aliases[fake.alias] = _phys(fake, to)
    return run


def test_real_index_replaced_by_an_alias_midway_reruns_on_the_new_index(es):
    _legacy(es)
    es.script[2] = _migrate(es, 2)                    # BM25 の後・kNN の前に、実の索引が別名へ置き換わる（要求は失敗しない）
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason is None and _docs(hits) == {_phys(es, 2)}
    assert [p.split("/")[1] for p in es.search_paths[-3:]] == [_phys(es, 2)] * 3


def test_real_index_without_an_alias_is_not_rerun(es):
    _legacy(es)
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason is None and _docs(hits) == {es.alias} and len(es.search_paths) == 3


def test_change_during_the_rerun_does_not_run_a_third_time(es):
    es.script[2] = _swap(es, 2, drop=1)
    es.script[4] = _swap(es, 3, drop=2)               # やり直しの kNN の前にもう一度変わる
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason == "hybrid_query_failed" and _docs(hits) == {_phys(es, 2)}
    assert len(es.search_paths) == 4 and es.search_paths[-1].startswith(f"/{_phys(es, 2)}/")


def test_knn_failure_with_unmoved_alias_is_not_rerun(es):
    es.knn_error = 500
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason == "hybrid_query_failed" and _docs(hits) == {_phys(es, 1)} and len(es.search_paths) == 2


def test_alias_name_is_used_when_there_is_no_alias(es):
    es.indices[es.alias] = es.indices.pop(_phys(es, 1))
    del es.aliases[es.alias]
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason is None and _docs(hits) == {es.alias}
    assert {p.split("/")[1] for p in es.search_paths} == {es.alias}


def test_alias_name_is_used_when_the_alias_cannot_be_read(es):
    es.alias_error = True
    hits, reason = search.search(WORLD, "検索語", k=5, settings={}, scope_paths=scope_sel.ALL)
    assert reason is None and _docs(hits) == {_phys(es, 1)}
    assert {p.split("/")[1] for p in es.search_paths} == {es.alias}


def test_search_and_parent_chunk_lookup_in_one_group_use_the_same_index(es):
    es.script[2] = _swap(es, 2)

    def call():
        hits, _ = search.search(WORLD, "検索語", k=5, settings={}, vector=False, scope_paths=scope_sel.ALL)
        return hits, search.chunk_ids_for_parent(WORLD, "a.md", ["p1"])

    hits, _ids = reading.one_index(WORLD, call)
    assert _docs(hits) == {_phys(es, 1)}
    assert [p.split("/")[1] for p in es.search_paths] == [_phys(es, 1)] * 2


def test_tool_dispatch_es_search_wraps_the_whole_call(es, monkeypatch):
    from sherpa import tool_dispatch
    from sherpa.parts.read.kb_tools import dispatch
    es.script[2] = _swap(es, 2)
    seen = []

    def fake_run_tool(name, args, world, scope_paths, **kw):
        search.search(world, "検索語", k=5, settings={}, vector=False, scope_paths=scope_sel.ALL)
        search.chunk_ids_for_parent(world, "a.md", ["p1"])
        return {}, set(), [], []

    monkeypatch.setattr(dispatch, "run_tool", fake_run_tool)
    tool_dispatch.run_tool("es_search", {}, WORLD, scope_sel.ALL)
    seen = {p.split("/")[1] for p in es.search_paths}
    assert seen == {_phys(es, 1)} and len(es.search_paths) == 2


def test_priority_queries_go_to_the_same_index(es, monkeypatch):
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({WORLD: [{"path": "ZZspec", "kind": "priority", "outside_scope": False}]}))
    monkeypatch.setattr(path_rules, "_last_good", None)
    monkeypatch.setattr(path_rules, "_fail_until", 0.0)
    monkeypatch.setattr(path_rules, "_TYPE_CACHE", {})
    es.script[2] = _swap(es, 2)
    hits, _ = search.search(WORLD, "検索語", k=5, settings={}, vector=False, scope_paths=scope_sel.ALL)
    assert _docs(hits) == {_phys(es, 1)}
    assert {p.split("/")[1] for p in es.search_paths} == {_phys(es, 1)} and len(es.search_paths) == 2
