"""公開時から変更・削除された原本を検索の候補から外す。"""
from sherpa import scope_sel
from sherpa.es import search
from sherpa.publication import sources
from tests.unit.test_es_vector_byte import _CURRENT, _search_env


def test_original_and_archive_excluded_before_ranking(monkeypatch):
    bodies, _ = _search_env(monkeypatch, _CURRENT)
    stale = ["demo/book.zip", "demo/old.md"]
    monkeypatch.setattr(sources, "excluded", lambda world: frozenset(stale))
    search.search_exact("w", ["A"], scope_paths=scope_sel.ALL)
    search.search("w", "q", scope_paths=scope_sel.ALL, exact=["A"])
    search.search_knn_only("w", "q", scope_paths=scope_sel.ALL)
    assert len(bodies) == 4
    for body in bodies:
        clause = body.get("query", body)
        filters = (clause.get("knn") or clause["bool"])["filter"]
        assert {"bool": {"must_not": [{"terms": {"doc_id": stale}}, {"terms": {"scopes": stale}}]}} in filters
    search.chunk_ids_for_parent("w", "demo/book.zip/inner.txt", ["p"])
    assert len(bodies) == 4
    search.chunk_ids_for_parent("w", "demo/book.zip2/inner.txt", ["p"])
    assert len(bodies) == 5


def test_size_requires_every_concrete_index(monkeypatch):
    from sherpa.es import base, indices

    alias = base._index("demo")
    size = {"index": alias, "pri.store.size": "43"}

    def request(method, path):
        return rows if "pri.store.size" in path else [{"index": alias}]

    monkeypatch.setattr(base, "_req", request)
    for rows in ([], [{"index": alias}], [dict(size, index="other")], [{"index": alias, "pri.store.size": None}]):
        assert indices.store_bytes("demo") is None
    rows = [size]
    assert indices.store_bytes("demo") == 43


def test_index_listing_distinguishes_absence_from_invalid_response(monkeypatch):
    from sherpa.es import base, indices

    monkeypatch.setattr(base, "_req", lambda *_: rows)
    for rows in ({}, [None], [{}], [{"index": None}], [{"index": " "}]):
        assert indices.store_bytes("demo") is None
    rows = []
    assert indices.store_bytes("demo") == 0
