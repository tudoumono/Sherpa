"""付け替え・片付け・別名とメタの読み取り（`es_publish`・`es.indices`）: ES が「索引・別名が無い」と答えた 404 だけを「無い」とし、
本文の無い 404（ES の形でない 404）は確かめられないとして扱う。付け替えは送らず、索引は消したことにしない。外部境界 `es.base._http` だけ差し替える。
"""
from __future__ import annotations

import urllib.error

import pytest
from _es_doc_fake import DocEs, _http

from sherpa import es_publish
from sherpa.es import base, indices
from tests._replace_row import offline_row

W = "w"


@pytest.fixture
def es(monkeypatch):
    fake = DocEs(W)
    monkeypatch.setattr(base, "_http", fake.req)
    return fake


def test_swap_is_not_sent_when_the_alias_lookup_is_an_unconfirmed_404(es):
    old = es.aliases[es.alias]
    new = es.alias + "-g2"
    es.indices[new] = {"meta": {}, "docs": {}, "block": False, "deleted": 0, "settings": {}}
    es.fail.append(("GET", "/_alias/", _http("/_alias/", 404)))
    state = es_publish.activate_index(W, new, row=offline_row(W))
    assert state == es_publish.NOT_ACTIVATED
    assert not any(m == "POST" and p == "/_aliases" for m, p, _b in es.log)
    assert es.aliases[es.alias] == old and old in es.indices


@pytest.mark.parametrize("read", [indices._alias_targets, indices._concrete_indices])
def test_listing_reads_treat_an_unconfirmed_404_as_unknown(es, read):
    es.fail.append(("GET", "/_", _http("/_", 404)))
    assert read(W) is None


def test_alias_read_treats_es_alias_missing_as_none_found(es):
    es.aliases.clear()
    assert indices._alias_targets(W) == []


def test_meta_read_treats_an_unconfirmed_404_as_unreadable(es):
    es.fail.append(("GET", "/_mapping", _http("/_mapping", 404)))
    assert indices._index_meta_read(W) == (None, True)
    es.fail.clear()
    es.indices.clear()
    es.aliases.clear()
    assert indices._index_meta_read(W) == (None, False)


def test_vectors_check_keeps_the_index_on_an_unconfirmed_404(es):
    es.fail.append(("GET", "/_mapping", _http("/_mapping", 404)))
    assert es_publish.index_has_vectors(W) is True


def test_deleting_the_world_is_not_done_on_an_unconfirmed_404(es):
    live = es.aliases[es.alias]
    es.fail.append(("DELETE", "/" + live, _http("/" + live, 404)))
    assert es_publish.delete_world(W, row=offline_row(W)) is False


def test_deleting_an_orphan_fails_on_an_unconfirmed_404(es):
    live = es.aliases[es.alias]
    es.fail.append(("DELETE", "/" + live, _http("/" + live, 404)))
    with pytest.raises(urllib.error.HTTPError):
        es_publish.delete_orphan(es.alias, row=offline_row(W))
