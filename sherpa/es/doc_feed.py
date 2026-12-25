"""作り直しの Pass1 が組み立てた断片を、上限の中で Pass2 へ渡す。
設計: docs/design/rag.md「ES 索引の構成」
"""
from __future__ import annotations

from collections import deque
from pathlib import Path
from sys import getsizeof

from . import doc_chunks, doc_marks

_HOLD_MAX_BYTES = 32 * 1024 * 1024      # 渡し終えていない断片の合計の上限（見積もり）
_HOLD_DOC_MAX_BYTES = 8 * 1024 * 1024   # 1 文書の上限（超えた文書は Pass2 が読み直す）
_RECORD_BYTES = 512  # 断片の ID・タプル・リストの枠


def _value_bytes(value, depth=0) -> int:
    if depth > 8:
        return _HOLD_DOC_MAX_BYTES + 1
    size = getsizeof(value)
    if isinstance(value, dict):
        for key, item in value.items():
            size += getsizeof(key) + _value_bytes(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            size += _value_bytes(item, depth + 1)
    return size


def _size(body: dict, text: str) -> int:
    """位置情報などの可変長の欄も含め、共有する値も断片ごとに数える。"""
    return _RECORD_BYTES + getsizeof(text) + _value_bytes(body)


class DocFeed:
    """文書を同じ順に 1 回ずつ、Pass1 は `read`、Pass2 は `take` で受け取る。`share` が偽なら、どちらもその場で読む。
    守ること: 印は断片より先に取る（読む間に変わった文書を、次の部分更新が取り逃がさない）。"""

    def __init__(self, world: str, derived: Path | None, rag_exts: frozenset, res_map: dict, *, share: bool):
        self._world, self._derived, self._rag_exts, self._res_map, self._share = world, derived, rag_exts, res_map, share
        self._ready: deque = deque()   # (印, 断片の列か None, 見積もり)。None なら再読
        self._held = 0
        self._lent = 0                 # `take` が最後に渡した分（次の `take` まで持っているとみなす）

    def _records(self, d: dict) -> tuple:
        return doc_chunks._iter_doc_chunk_records(self._world, d, self._derived, self._rag_exts, self._res_map)

    def _mark(self, d: dict) -> str | None:
        return doc_marks.doc_mark(self._world, d, self._derived, self._rag_exts, self._res_map)

    def read(self, d: dict):
        """Pass1 へ断片を渡す（ES に入れない文書は None）。守ること: 返した断片は最後まで受け取る。"""
        if not self._share:
            return self._records(d)[0]
        mark = self._mark(d)
        chunk_iter, degraded = self._records(d)
        if degraded:
            self._ready.append(None)
            return chunk_iter
        if chunk_iter is None:
            self._ready.append((mark, None, 0))
            return None
        return self._keep(mark, chunk_iter)

    def _keep(self, mark: str | None, chunk_iter):
        kept: list | None = []
        size = 0
        for record in chunk_iter:
            if kept is not None:
                size += _size(record[1], record[2])
                if size > _HOLD_DOC_MAX_BYTES or self._held + size > _HOLD_MAX_BYTES:
                    kept = None
                    self._ready.append(None)
                else:
                    kept.append(record)
            yield record
        if kept is not None:
            self._held += size
            self._ready.append((mark, kept, size))

    def waiting(self) -> bool:
        """次の文書を Pass1 がまだ読み終えていないか（上限を超えた文書は待たない）。"""
        return self._share and not self._ready

    def take(self, d: dict) -> tuple:
        """Pass2 へ `(印, 断片か None, 使えなかった理由)` を渡す。"""
        self._held -= self._lent
        self._lent = 0
        ready = self._ready.popleft() if self._share else None
        if ready is None:
            return self._mark(d), *self._records(d)
        mark, kept, self._lent = ready
        if kept and "line" in kept[0][1] and Path(d["name"]).suffix.lower() in self._rag_exts:
            return self._mark(d), *self._records(d)
        if kept and d.get("md_path") and "extraction_method" not in kept[0][1]:
            if meta := doc_chunks._provenance_meta(d):
                for _, body, _, _ in kept:
                    body.update(meta)
        return mark, None if kept is None else iter(kept), None
