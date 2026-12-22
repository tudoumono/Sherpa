"""grep の走査先と、部分的に照合できたときの検索対象。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import NamedTuple

from . import grep_ocr, scope_infer


class VerifiedRag(NamedTuple):
    root: Path
    documents: frozenset[str]


def _count_unreadable_dir(stats: dict | None):
    """`os.walk` の `onerror`。読めなかったフォルダを `stats["unreadable_dirs"]` に数える。"""
    def _on_error(_err: OSError) -> None:
        if stats is not None:
            stats["unreadable_dirs"] = stats.get("unreadable_dirs", 0) + 1
    return _on_error


def _walk_pruned(root: Path, stats: dict | None = None):
    """`root` 配下の全エントリ（ファイル・フォルダ）を返す。版管理の記録のフォルダ（`scope_infer.VCS_DIR_NAMES`）には入らない。シンボリックリンクは辿らない。
    読めなかったフォルダは `stats["unreadable_dirs"]` に数える。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_count_unreadable_dir(stats)):
        dirnames[:] = [d for d in dirnames if not scope_infer.is_vcs_dir_name(d)]
        base = Path(dirpath)
        for name in dirnames:
            yield base / name
        for name in filenames:
            yield base / name


def _prepare_roots(world: str, roots, ocr: bool = False):
    """`(roots_spec, wd, der_rag)`。`roots_spec` は `(root, is_derived)` のリスト（derived＝Office→決定的 MD の置き場・rel は元 Office に対応＝末尾 .md を剥がす）。
    `ocr` なら OCR の平文の木を `(root, grep_ocr.OCR_ROOT)` で最後に足す。"""
    from . import worlds  # 遅延 import（循環回避）
    if roots is not None:
        return [(Path(r), False) for r in roots], None, None
    wd = worlds.world_dir(world)
    roots_spec = [(wd, False)] if wd else []
    from .publication import sources
    derived = sources.derived_roots(world)
    if derived is None:
        verified = sources.verified_documents(world)
        if not verified:
            return roots_spec, wd, None
        root = worlds.derived_dir(world)
        rag = root / "rag"
        for directory in (rag, root / "md"):
            if not directory.is_symlink() and directory.is_dir():
                roots_spec.append((directory, True))
        return roots_spec, wd, VerifiedRag(rag, verified)
    der_md, der_rag, der_archives = derived
    for root in (der_archives, der_rag, der_md):
        if root.is_dir():
            roots_spec.append((root, root != der_archives))
    ocr_root = grep_ocr.text_root(world) if ocr else None
    if ocr_root is not None:
        roots_spec.append((ocr_root, grep_ocr.OCR_ROOT))
    return roots_spec, wd, der_rag
