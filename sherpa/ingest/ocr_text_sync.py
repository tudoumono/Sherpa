"""通常の取り込みが派生を公開した後に、原本が消えた・中身が変わった文書の grep 用の OCR の平文を消す（OCR の設定や仕事の残りに依らない）。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import gzip
import logging
import re
import zlib
from pathlib import Path
from typing import Iterable

from . import derived_generation, evidence_ir, ocr_text


_log = logging.getLogger("sherpa")
# Evidence の JSON は鍵の順に並ぶので、原本の識別（`source`）は末尾にある
_SOURCE_RE = re.compile(rb'"source":\{"content_hash":"(sha256:[0-9a-f]{64})"')
_TAIL_BYTES = 4096
_RECHECK = ".recheck-all"


def evidence_content_hash(path: Path) -> str | None:
    """公開中の Evidence の原本の内容のハッシュ。読めなければ None。"""
    tail = b""
    try:
        with open(path, "rb") as raw:
            gzipped = raw.read(2) == b"\x1f\x8b"
            raw.seek(0)
            stream = gzip.GzipFile(fileobj=raw) if gzipped else raw
            while block := stream.read(1024 * 1024):
                tail = (tail + block)[-_TAIL_BYTES:]
    except (OSError, EOFError, zlib.error):
        return None
    found = _SOURCE_RE.search(tail)
    if found is not None:
        return found.group(1).decode("ascii")
    try:
        return evidence_ir.read_json_file(path).source.content_hash
    except (OSError, ValueError):
        return None


def changed_rels(previous: dict | None, current: dict) -> list[str] | None:
    """前に確定した明細と今の明細（`rel -> [mtime_ns, ctime_ns, size]`）で、原本が増えた・変わった・消えた文書。前の明細が無ければ None（全部）。"""
    if previous is None:
        return None
    return sorted({rel for rel, entry in previous.items() if list(current.get(rel) or ()) != list(entry)}
                  | {rel for rel in current if rel not in previous})


def _candidates(tree: Path, rels: Iterable[str] | None, tracked: set[str]) -> list[str]:
    """見る文書。`rels` の文書と、その下にある平文と OCR の記録のある文書（アーカイブの中の文書）。`rels` が None なら平文の木の全部と OCR の記録のある文書の全部。"""
    if rels is None:
        return sorted(set(ocr_text.list_texts(tree)) | tracked)
    wanted = set(rels)
    found = set(wanted)
    for rel in wanted:
        inner = tree.joinpath(*rel.split("/"))
        if inner.is_dir() and not inner.is_symlink():
            found.update(f"{rel}/{member}" for member in ocr_text.list_texts(inner))
    for rel in tracked:
        parts = rel.split("/")
        if any("/".join(parts[:depth]) in wanted for depth in range(1, len(parts))):
            found.add(rel)
    return sorted(found)


def current_content_hash(world: str, source_rel_path: str) -> str | None:
    """公開中の派生にある、その文書の Evidence の原本の内容のハッシュ。Evidence が無い・読めなければ None。"""
    from .. import worlds
    ir_root = derived_generation.active_ir_dir(worlds.derived_dir(world))
    evidence = ir_root / (source_rel_path + ".evidence.json")
    return evidence_content_hash(evidence) if evidence.is_file() else None


def drop_outdated(world: str, *, rels: Iterable[str] | None = None) -> int:
    """`rels` の文書（とその下のアーカイブの中の文書）の平文のうち、公開中の派生に Evidence が無いものと、
    Evidence の内容のハッシュが平文の見出しと違うものを消す。`rels` の省略は平文の木の全部。消した数を返す。
    守ること: 1 文書ごとに OCR の公開と同じ文書の lock の中で、Evidence と平文を確かめてから消す（OCR の記録のある文書は平文が無くても lock を待つ）。
    """
    from .. import worlds
    from ..store import ocr_documents
    try:
        tree = ocr_text.tree_dir(worlds.observation_dir(world))
    except ValueError:
        return 0
    tracked = set(ocr_documents.list_tracked_documents(world))
    removed = 0
    with ocr_documents.document_locks(world) as lock:
        for rel in _candidates(tree, rels, tracked):
            try:
                path = ocr_text.document_path(tree, rel)
            except ValueError:
                continue
            if rel not in tracked and not path.is_file():
                continue
            with lock(rel):
                if not path.is_file():
                    continue
                header = ocr_text.read_header(path)
                if header is None or header["content"] != current_content_hash(world, rel):
                    removed += ocr_text.remove(tree, rel)
    if removed:
        _log.info("ocr text: 原本が消えた・中身が変わった文書の平文を %d 件消しました: world=%s", removed, world)
    return removed


def drop_outdated_quietly(world: str, *, rels: Iterable[str] | None = None) -> bool:
    """`drop_outdated` を呼ぶ。失敗したら知らせて、次の回が平文の木の全部を照らす印を残す（取り込みを止めない）。消し終えたら True。"""
    try:
        drop_outdated(world, rels=rels)
        return True
    except Exception:
        _log.warning("ocr text: 古い平文を消せませんでした（次の取り込みが平文の全部を照らします）: world=%s", world, exc_info=True)
    marker = _recheck_marker(world)
    try:
        if marker is not None and not marker.parent.is_symlink():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
    except OSError:
        _log.error("ocr text: 平文の全部を照らす印を残せませんでした: world=%s", world, exc_info=True)
    return False


def _recheck_marker(world: str) -> Path | None:
    """片付けに失敗した印（平文の木の直下）。"""
    from .. import worlds
    try:
        return ocr_text.tree_dir(worlds.observation_dir(world)) / _RECHECK
    except ValueError:
        return None


def _drop_all_if_marked(world: str) -> bool:
    """印があれば平文の木の全部を照らし、消し終えたら印を消す。印があれば True。"""
    marker = _recheck_marker(world)
    if marker is None or not marker.is_file():
        return False
    if drop_outdated_quietly(world):
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            _log.warning("ocr text: 平文の全部を照らす印を消せませんでした: world=%s", world, exc_info=True)
    return True


def drop_if_marked(world: str) -> None:
    """原本の変わらない回が、前の回の片付けの失敗の印があるときだけ平文の木の全部を照らす。"""
    _drop_all_if_marked(world)


def drop_after_publish(world: str, manifest: dict | None) -> None:
    """全体の取り込みが派生を公開した後と、明細を確定する前に、前に確定した明細（`last_manifest`）から原本が増えた・変わった・消えた文書だけを見て
    古い平文を消す。何度呼んでも同じ。前の明細が無い・読めない・前の回の片付けの失敗の印があるときは平文の木の全部を見る。失敗は知らせて印を残す。
    """
    if _drop_all_if_marked(world):
        return
    from .. import store
    try:
        previous = (store.get_world(world) or {}).get("last_manifest")
    except Exception:
        previous = None
    drop_outdated_quietly(world, rels=changed_rels(previous, manifest or {}))
