"""ES 索引試験の共通設定・文書と bulk 送信の記録。"""
from __future__ import annotations

import io
import json
import urllib.error

import pytest
from _es_doc_fake import index_not_found

from sherpa import corpus_docs, doc_text, embeddings, es_publish
from sherpa import worlds as sherpa_worlds
from sherpa.es import base as es_base
from sherpa.es import build, indices


def missing_alias(path: str) -> urllib.error.HTTPError:
    """別名が存在しないことを ES が確認した場合の 404。"""
    alias = path.rsplit("/", 1)[-1]
    body = json.dumps({"error": f"alias [{alias}] missing", "status": 404}).encode()
    return urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(body))


@pytest.fixture(autouse=True)
def _path_rules_without_db(monkeypatch):
    """管理者の優先・除外は「設定なし」を env で渡す（この設定の読み取りが DB の読み取り回数と、読めなかった後の待ち時間に混ざらないようにする）。"""
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", "{}")


_F32_013 = [42, 85, 127]   # ES へ送る値は [0.1, 0.2, 0.3] を最大の絶対値で割って 127 倍した整数


class _Bulk:
    """`_req` の差し替え。bulk 送信だけを記録する。"""

    def __init__(self):
        self.payloads: list[str] = []
        self.paths: list[str] = []

    def req(self, method, path, body=None, **kw):
        if method == "GET" and path.endswith("/_mapping"):
            raise index_not_found(path)
        if isinstance(path, str) and "_bulk" in path:
            self.payloads.append(body)
            self.paths.append(path)
        return {}

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(ln) for p in self.payloads
                for i, ln in enumerate(p.strip().split("\n")) if i % 2 == 1]

    def of(self, doc_id: str) -> list[dict]:
        return [b for b in self.bodies if b["doc_id"] == doc_id]


def _index_env(monkeypatch, docs=(), *, read=None, ec=None, tmp_path=None) -> _Bulk:
    """`index_world` を ES・embed 無しで走らせる共通土台。`ec` を渡すと埋め込み設定済み
    （実キャッシュ機構は `tmp_path` 配下を使い、`embeddings.embed` はテスト側で差し替える）。"""
    docs = list(docs)
    monkeypatch.setattr(corpus_docs, "world_documents", lambda w, **kw: docs)
    monkeypatch.setattr(doc_text, "read_world_doc_text", read or (lambda w, d: "本文1\n本文2"))
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(es_publish, "delete_world", lambda w: True)
    monkeypatch.setattr(build, "_drop_stale_physicals", lambda w, **k: True)
    monkeypatch.setattr(indices, "ensure_index", lambda w, dim=None, emeta=None: True)
    if ec is None:
        monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    else:
        monkeypatch.setattr(sherpa_worlds, "derived_dir", lambda w: tmp_path / w)
        monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec)
        monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    bulk = _Bulk()
    monkeypatch.setattr(es_base, "_req", bulk.req)
    return bulk


_EC = {"provider": "p", "model": "m", "dim": 3}


def _doc(name, **kw):
    return {"name": name, "md_path": None, "top_scope": "t", **kw}


_NEIGHBOR_KEYS = ("previous_chunk_id", "next_chunk_id", "parent_id", "logical_record_id", "section_path")
