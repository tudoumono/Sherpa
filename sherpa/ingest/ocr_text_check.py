"""資料フォルダの OCR の公開の記録と grep 用の平文を照らし、欠け・壊れ・孤児を数える（修復も）。明示に流す診断だけが呼ぶ。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import ocr_text, ocr_text_sync, text_kind


def _source_missing(world: str, source_rel_path: str) -> bool:
    """資料フォルダの原本の置き場があり、その文書のファイルだけが無いなら True。
    守ること: 原本は stat するだけ（書かない・消さない・動かさない）。
    """
    from .. import worlds
    root = worlds.world_dir(world)
    if root is None or not os.path.isdir(root):
        return False
    try:
        os.stat(Path(root).joinpath(*Path(source_rel_path).parts))
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _drop_unless_published(world: str, tree: Path, source_rel_path: str) -> bool:
    """平文を、OCR の公開と同じ文書の lock の中で最新の公開の記録・今の Evidence・平文の見出しと照らし直し、
    今の公開の平文でなければ消す。消したら True。
    """
    from ..store import ocr_documents
    with ocr_documents.document_lock(world, source_rel_path):
        path = ocr_text.document_path(tree, source_rel_path)
        state = ocr_documents.publication_state(world, source_rel_path)
        if (not text_kind.is_sensitive_doc_id(source_rel_path) and state is not None and state["published_hash"]
                and state["published_seq"] == state["change_seq"]
                and ocr_text_sync.current_content_hash(world, source_rel_path) == state["source_content_hash"]
                and ocr_text.is_current(path, source_rel_path=source_rel_path,
                                        source_content_hash=str(state["source_content_hash"]),
                                        published_hash=str(state["published_hash"]))):
            return False
        return ocr_text.remove(tree, source_rel_path)


def check_world(world: str, *, observation_root: str | Path, repair: bool = False) -> dict[str, Any]:
    """公開済みの文書の平文の欠け（`missing`）・見出しが合わない（`broken`）・秘匿名の文書の平文（`withheld`）・
    原本も公開の記録も無い平文と、公開の記録が公開中の派生の Evidence と合わない（無い）文書の平文（`orphans`）を数える。
    `repair` なら欠け・壊れを DB から作り直し、ほかは消す。
    """
    # ① 公開の記録を読む ② 記録ごとに今の Evidence と平文を照らす ③ 記録の無い平文の原本を確かめる ④ 直す
    from ..store import ocr_documents
    tree = ocr_text.tree_dir(observation_root)
    published = {str(row["source_rel_path"]): row for row in ocr_documents.published_documents(world)}
    tracked = set(ocr_documents.list_tracked_documents(world))
    found: dict[str, list[str]] = {"missing": [], "broken": [], "withheld": [], "orphans": []}
    for rel, row in published.items():
        path = ocr_text.document_path(tree, rel)
        if text_kind.is_sensitive_doc_id(rel):
            if path.exists():
                found["withheld"].append(rel)
        elif ocr_text_sync.current_content_hash(world, rel) != row["source_content_hash"]:
            if path.is_file():
                found["orphans"].append(rel)
        elif not path.is_file():
            if ocr_text.expected_text(world, rel)[1] is not None:      # 検索できる文字が無い文書は平文を置かない
                found["missing"].append(rel)
        elif not ocr_text.is_current(path, source_rel_path=rel, source_content_hash=str(row["source_content_hash"]),
                                     published_hash=str(row["published_hash"])):
            found["broken"].append(rel)
    for rel in ocr_text.list_texts(tree):
        if rel not in published and (rel not in tracked or _source_missing(world, rel)):
            found["orphans"].append(rel)
    repaired = 0
    if repair:
        for rel in found["missing"] + found["broken"]:
            repaired += ocr_text.rebuild(world, rel, observation_root=observation_root) == "written"
        for rel in found["withheld"] + found["orphans"]:
            repaired += _drop_unless_published(world, tree, rel)
    return {"published": len(published), **{key: len(value) for key, value in found.items()},
            "repaired": repaired, "examples": {key: value[:5] for key, value in found.items() if value}}
