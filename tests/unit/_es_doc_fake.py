"""`es.doc_replace.replace_documents` の単体試験用の、状態つきの偽の ES と土台。test_ 接頭辞でないので収集されない。

外部境界 `es.base._req` を差し替える。索引ごとに文書・`_meta`・書き込み禁止・削除済みの断片の数・設定を持ち、索引の作成・複製・
書き込み禁止・件数（query つき）・scroll・bulk（index／delete）・`_stats/docs`・別名の付け替えに答える。受けた要求は `log` に残す。
"""
from __future__ import annotations

import copy
import io
import json
import shutil
import threading
import urllib.error

from sherpa import corpus_docs, worlds; from sherpa.es import base, doc_chunks; from sherpa.ingest import importance

CONTENT_SIG = "c1"


def _http(path: str, code: int, body: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(path, code, "err", {}, io.BytesIO(json.dumps(body).encode()) if body else None)


def index_not_found(name: str) -> urllib.error.HTTPError:
    """ES が「索引が無い」と答える 404（本文の `error.type` が `index_not_found_exception`）。"""
    return _http(name, 404, {"error": {"type": "index_not_found_exception", "reason": f"no such index [{name}]"}, "status": 404})


class DocEs:
    def __init__(self, world: str = "w", docs: dict | None = None):
        self.alias = base._index(world)
        self.first = self.alias + "-g1"
        self.indices = {self.first: {"meta": {"content_sig": CONTENT_SIG, "doc_count": len(docs or {})},
                                     "docs": copy.deepcopy(docs or {}), "block": False, "deleted": 0, "settings": {}}}
        self.aliases = {self.alias: self.first}
        self.log: list = []
        self.fail: list = []            # (method, path の一部, 投げる例外)
        self.bulk_to: list = []         # bulk を受けた索引名
        self.drop_swap_effect = False   # 付け替えを受けても効かせない（応答は落とす）
        self.free = 10 ** 12            # データ置き場の空き（バイト）
        self.size = 1000                # 索引 1 つの大きさ（バイト）
        self._scrolls: dict = {}
        self._lock = threading.Lock()
        self.bulk_status: int | None = None   # 決めれば bulk をその HTTP 状態で断る

    def _resolve(self, name: str) -> str:
        if name in self.indices:
            return name
        if name in self.aliases:
            return self.aliases[name]
        raise index_not_found(name)

    @classmethod
    def _match(cls, body: dict, q: dict, _id: str = "") -> bool:
        if "term" in q:
            (field, value), = q["term"].items()
            return body.get(field) == value
        if "terms" in q:
            (field, values), = q["terms"].items()
            return body.get(field) in values
        if "ids" in q:
            return _id in q["ids"]["values"]
        if "exists" in q:
            return q["exists"]["field"] in body
        if "match_all" in q:
            return True
        b = q.get("bool") or {}
        return (all(cls._match(body, f, _id) for f in [*(b.get("filter") or []), *(b.get("must") or [])])
                and not any(cls._match(body, f, _id) for f in b.get("must_not") or []))

    def _hits(self, idx: dict, q: dict, source) -> list:
        out = []
        for i, b in idx["docs"].items():
            if self._match(b, q, i):
                h = {"_id": i}
                if source is not False:
                    h["_source"] = {k: v for k, v in b.items() if k != "embedding" and (source is True or k in source)}
                out.append(h)
        return out

    def req(self, method, path, body=None, ndjson=False, timeout=None):
        self.log.append((method, path, body))
        for m, sub, exc in self.fail:
            if m == method and sub in path:
                raise exc
        p = path.split("?")[0]
        if p == "/":
            return {}
        if p == "/_nodes/stats/fs":
            return {"nodes": {"n": {"fs": {"total": {"available_in_bytes": self.free}}}}}
        if p.startswith("/_alias/"):
            a = p[len("/_alias/"):]
            if a not in self.aliases:
                raise _http(path, 404, {"error": f"alias [{a}] missing", "status": 404})
            return {self.aliases[a]: {"aliases": {a: {}}}}
        if p.startswith("/_cat/indices/"):
            pat = p[len("/_cat/indices/"):]
            if pat.endswith("*"):
                return [{"index": n} for n in sorted(self.indices) if n.startswith(pat[:-1])]
            return [{"index": n, "store.size": str(self.size)} for n in pat.split(",")]
        if p.startswith("/_cluster/health/"):
            return {"timed_out": False, "status": "yellow"}
        if p == "/_aliases":
            return self._aliases(body)
        if p == "/_search/scroll":
            return self._scroll(method, body)
        if "/_clone/" in p:
            src, dst = p[1:].split("/_clone/")
            if not self.indices[src]["block"]:
                raise _http(path, 400)
            self.indices[dst] = {**copy.deepcopy(self.indices[src]), "block": False}
            return {"acknowledged": True}
        if method == "PUT" and p.count("/") == 1 and not p.startswith("/_"):
            self.indices[p[1:]] = {"meta": dict(((body or {}).get("mappings") or {}).get("_meta") or {}), "docs": {},
                                   "block": False, "deleted": 0, "settings": dict((body or {}).get("settings") or {})}
            return {"acknowledged": True}
        if method == "DELETE" and p.count("/") == 1:
            self.indices.pop(p[1:], None)
            return {"acknowledged": True}
        name, _, tail = p[1:].partition("/")
        idx = self.indices[self._resolve(name)]
        return self._on_index(self._resolve(name), idx, method, "/" + tail, path, body)

    def _aliases(self, body: dict) -> dict:
        if self.drop_swap_effect:
            raise TimeoutError("response lost")
        for act in body["actions"]:
            if "remove" in act and self.aliases.get(act["remove"]["alias"]) == act["remove"]["index"]:
                del self.aliases[act["remove"]["alias"]]
            if "add" in act:
                self.aliases[act["add"]["alias"]] = act["add"]["index"]
        return {"acknowledged": True}

    def _scroll(self, method: str, body: dict) -> dict:
        if method == "DELETE":
            return {}
        pages = self._scrolls[body["scroll_id"]]
        return {"_scroll_id": body["scroll_id"], "hits": {"hits": pages.pop(0) if pages else []}}

    def _on_index(self, name: str, idx: dict, method: str, tail: str, path: str, body):
        if tail == "/_mapping":
            if method == "PUT":
                idx["meta"] = dict(body.get("_meta") or {})
                return {"acknowledged": True}
            return {name: {"mappings": {"_meta": idx["meta"]}}}
        if tail == "/_count":
            if body:
                return {"count": len(self._hits(idx, body["query"], False))}
            return {"count": len(idx["docs"])}
        if tail == "/_block/write":
            idx["block"] = True
            return {"acknowledged": True}
        if tail == "/_settings":
            if "index.blocks.write" in (body or {}):
                idx["block"] = False
            idx["settings"] = {**idx.get("settings", {}), **(body or {})}
            return {"acknowledged": True}
        if tail == "/_stats/docs":
            return {"indices": {name: {"primaries": {"docs": {"count": len(idx["docs"]), "deleted": idx.get("deleted", 0)}}}}}
        if tail == "/_refresh":
            return {}
        if tail == "/_bulk":
            return self._bulk(name, idx, body)
        if tail == "/_search":
            if "scroll=" in path:
                hits = self._hits(idx, body["query"], body["_source"])
                step = body["size"]
                pages = [hits[s:s + step] for s in range(0, len(hits), step)]
                sid = f"s{len(self._scrolls)}"
                self._scrolls[sid] = pages
                return {"_scroll_id": sid, "hits": {"hits": pages.pop(0) if pages else []}}
            return {"hits": {"hits": []}}
        raise AssertionError(f"unhandled {method} {path}")

    def _bulk(self, name: str, idx: dict, text: str) -> dict:
        if idx["block"]:
            raise _http(name, 403)
        if self.bulk_status is not None:
            raise _http(name, self.bulk_status)
        lines = [json.loads(ln) for ln in text.strip("\n").split("\n")]
        with self._lock:
            self.bulk_to.append(name)
            i = 0
            while i < len(lines):
                act = lines[i]
                if "delete" in act:
                    idx["deleted"] = idx.get("deleted", 0) + (idx["docs"].pop(act["delete"]["_id"], None) is not None)
                    i += 1
                else:
                    idx["deleted"] = idx.get("deleted", 0) + (act["index"]["_id"] in idx["docs"])
                    idx["docs"][act["index"]["_id"]] = lines[i + 1]
                    i += 2
        return {"errors": False, "items": []}

    def chunks(self) -> dict:
        """別名から見える全部の断片 `{ID: 本文}`。"""
        return self.indices[self.aliases[self.alias]]["docs"]

    def visible(self, rel: str) -> set:
        """別名から見える `rel` の断片の ID の集合。"""
        docs = self.indices[self.aliases[self.alias]]["docs"]
        return {i for i, b in docs.items() if b.get("doc_id") == rel}


def chunk(rel: str, n: int, text: str | None = None, *, skip: bool = False) -> tuple:
    """`_iter_doc_chunk_records` が返す 1 件分 `(id, body, text, skip)`。"""
    t = text or f"{rel} の {n} 番目"
    return f"{rel}#{n}", {"doc_id": rel, "text": t}, t, skip


def patch_env(monkeypatch, tmp_path, es: DocEs, chunks: list | None, *, ec=None, branch: str = "office") -> None:
    """`replace_document` を偽の ES・偽の読み手で走らせる土台（ES と埋め込みの設定・置き場の空きの照会と、読み手だけ差し替える）。`chunks=None` は読み手が「断片なし」を返す（ソース）。"""
    from sherpa import embeddings
    monkeypatch.setattr(base, "_req", es.req)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 1024 ** 4})())
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_embed_system_settings_snapshot", lambda: {})
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec)
    monkeypatch.setattr(corpus_docs, "iter_world_documents",
                        lambda w, **kw: [{"name": "a.md", "md_path": None, "top_scope": "t", "branch": branch}])
    monkeypatch.setattr(importance, "resolve_for_world", lambda *a, **k: {})
    monkeypatch.setattr(worlds, "world_dir", lambda w: tmp_path)
    monkeypatch.setattr(worlds, "derived_rag_dir", lambda w: tmp_path / "rag")
    monkeypatch.setattr(doc_chunks, "_iter_doc_chunk_records", lambda *a, **k: (None if chunks is None else iter(chunks), None))
