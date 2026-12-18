"""文書ごとの「ES に入れる中身の印」。ES の部分更新は、控えた印と今の印を比べて変わった文書を決める。
設計: docs/design/rag.md「ES の部分更新」
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .. import doc_text, text_encoding
from ..ingest import importance
from ..store.es_marks import DocMark
from . import doc_chunks

MARK_VERSION = "1"   # 印の材料を変えたら上げる（全部の文書が変わった扱いになり、全体の作り直しへ戻る）
_READ_BLOCK = 1024 * 1024


def _feed_file(h, tag: str, path: Path) -> None:
    """`path` の中身を印へ混ぜる（無い・symlink はそれと分かる印だけ）。"""
    h.update(f"\x00{tag}\x00".encode("utf-8"))
    if path.is_symlink():
        h.update(b"symlink")
        return
    try:
        with open(path, "rb") as f:
            h.update(b"file")
            while block := f.read(_READ_BLOCK):
                h.update(block)
    except FileNotFoundError:
        h.update(b"absent")
    except OSError:
        h.update(b"unreadable")


def doc_mark(world: str, d: dict, derived_rag: Path | None, rag_exts: frozenset, res_map: dict | None) -> str | None:
    """1 文書の印。断片の本文とメタを決めるもの（分類・重要度の解決結果・派生の MD と来歴・rag の断片と正本、派生の無い文書は本文）のハッシュ。
    ES に入れない文書（読めない・ソース）は None。
    守ること: `doc_chunks._iter_doc_chunk_records` が読むものを全部混ぜる（混ぜ忘れた変化は部分更新が取り逃がす）。
    """
    if d.get("state") == "unreadable" or doc_chunks._is_source_doc(d):
        return None
    rel = d["name"]
    h = hashlib.sha256()
    head = [MARK_VERSION, text_encoding.DETECT_VERSION, rel, d.get("branch"), d.get("doctype"), d.get("top_scope"),
            importance.public_fields(res_map.get(rel)) if res_map else {}]
    h.update(json.dumps(head, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    if d.get("md_path"):
        _feed_file(h, "md", Path(d["md_path"]))
        _feed_file(h, "meta", Path(str(d["md_path"]) + ".meta.json"))
    else:
        text = doc_text.read_world_doc_text(world, d)
        h.update(b"\x00text\x00" + (b"absent" if text is None else b"text" + text.encode("utf-8")))
    if derived_rag is not None and Path(rel).suffix.lower() in rag_exts:
        _feed_file(h, "rag_chunks", derived_rag / (rel + ".rag_chunks.jsonl"))
        _feed_file(h, "rag_md", derived_rag / (rel + ".rag.md"))
    return "sha256:" + h.hexdigest()


def entry(mark: str | None, chunk_iter, degraded: dict | None) -> DocMark | None:
    """入れた結果を添えた控えの 1 行（`chunk_iter`・`degraded` は `_iter_doc_chunk_records` の返値）。ES に入れない文書は None。"""
    if mark is None:
        return None
    return DocMark(mark, chunk_iter is not None, (degraded or {}).get("reason"))
