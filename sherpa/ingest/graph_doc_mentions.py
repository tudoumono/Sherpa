"""グラフの言及の文書単位の差し替え: 全体の組立で作った言及の辞書の控えをグラフの保存世代と結び付けて派生の置き場に保存し、
控えの世代が公開中のグラフの世代と同じときだけ、作り直した文書の言及の線と Document ノードを Neo4j で差し替える。
設計: docs/design/rag.md「グラフの言及の文書単位の差し替え」
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import uuid
from pathlib import Path

from .. import build_marks, json_io, worlds
from ..store.replace_rows import ReplaceRow
from . import build_link, folder_corrections, graph, resolve_settings, world_neo4j, world_neo4j_mention

_log = logging.getLogger("sherpa.ingest.convert")

_DIR = "graph_mentions"
_HEAD = "head.json"
_GENERATION_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class IndexUnusable(RuntimeError):
    """控えが使えない（無い・公開中の世代と違う・版や設定の印が違う・読めない）。グラフには何も書いていない。"""


def _root(world: str) -> Path:
    return worlds.derived_dir(world) / _DIR


def _top_key(top) -> str:
    return hashlib.sha1(("\0" if top is None else "t:" + top).encode("utf-8")).hexdigest()[:16]


def stamp(world: str) -> dict:
    """控えを使ってよいかを決める印（言及の仕様の版・グラフの保存形式・突き合わせの上限・解決範囲の設定の印・ビルドの定義を読む場所の印）。"""
    return {"mention": graph.MENTION_SCHEMA_VERSION, "era": world_neo4j.GRAPH_SCHEMA_ERA,
            "min_len": graph.mention_min_len(), "max_per_doc": graph.mention_max_per_doc(),
            "resolve": resolve_settings.signature_of(world), "marks": build_link.marks_signature(build_marks.load(world))}


def save(world: str, generation: str, tops: dict, *, keep=()) -> None:
    """グラフの保存世代 `generation` を書いた後・切り替える前に、その世代の控え（`graph.mention_capture` の中身）を保存する。
    ① 一時の名前の置き場へトップフォルダごとの辞書と期を書き、最後に印を書く ② 世代の名前へ付け替える ③ `generation` と `keep` 以外の世代の控えを消す。
    守ること: 失敗しても取り込みは止めない（控えが無ければ文書単位の差し替えは全体の組み直しへ戻る）。
    """
    if not _GENERATION_RE.fullmatch(str(generation)):
        _log.warning("グラフの世代の名前が控えの置き場に使えません（言及の控えを保存しません）: world=%s", world)
        return
    root = _root(world)
    tmp = root / f".{generation}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        names = {}
        for top, body in tops.items():
            key = _top_key(top)
            json_io.write_json_atomic(tmp / "tops" / f"{key}.json", {"top": top, **body})
            names[key] = top
        json_io.write_json_atomic(tmp / _HEAD, {"generation": generation, "stamp": stamp(world), "tops": names})
        shutil.rmtree(root / generation, ignore_errors=True)
        os.replace(tmp, root / generation)
        for d in root.iterdir():
            if d.name not in {generation, *[k for k in keep if k]}:
                shutil.rmtree(d, ignore_errors=True)
        size = sum(p.stat().st_size for p in (root / generation).rglob("*") if p.is_file())
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        _log.warning("言及の控えを保存できませんでした（文書単位の差し替えは全体の組み直しへ戻ります）: world=%s", world, exc_info=True)
        return
    _log.info("言及の控えを保存しました: world=%s・トップフォルダ %d・%d バイト", world, len(tops), size)


def saver(world: str, tops: dict | None):
    """`world_neo4j.load_world(on_written=...)` に渡す、書いた世代の控えを保存する関数（控えが無ければ None）。"""
    if tops is None:
        return None
    return lambda draft: save(world, draft.generation, tops, keep=[draft.previous])


def _head(world: str, generation: str) -> dict | None:
    if not generation or not _GENERATION_RE.fullmatch(str(generation)):
        return None
    head = json_io.read_json(_root(world) / generation / _HEAD, default=None)
    return head if isinstance(head, dict) and head.get("generation") == generation else None


def check(world: str, generation: str | None) -> str | None:
    """世代 `generation` の控えを今使ってよいか。使えない理由（`graph_missing`・`index_missing`・`index_stale`）か None。"""
    if not generation:
        return "graph_missing"
    head = _head(world, generation)
    if head is None:
        return "index_missing"
    return None if head.get("stamp") == stamp(world) else "index_stale"


def load_top(world: str, generation: str, top) -> dict | None:
    """世代 `generation` の控えの、トップフォルダ `top` の分 `{"names", "periods"}`（その世代に無ければ None）。控えにあるのに読めなければ `IndexUnusable`。"""
    head = _head(world, generation)
    if head is None:
        raise IndexUnusable("index_missing")
    key = _top_key(top)
    if key not in (head.get("tops") or {}):
        return None
    body = json_io.read_json(_root(world) / generation / "tops" / f"{key}.json", default=None)
    if not isinstance(body, dict) or body.get("top") != top:
        raise IndexUnusable("index_unreadable")
    return {"names": body.get("names") or {}, "periods": body.get("periods") or {}}


def usable(world: str) -> str | None:
    """文書単位の差し替えが今使えるか（使えない理由か None）。控えが 1 つも無ければ Neo4j に問い合わせない。読むだけ。"""
    root = _root(world)
    if not root.is_dir() or not any((d / _HEAD).is_file() for d in root.iterdir()):
        return "index_missing"
    try:
        active = world_neo4j_mention.read_active(world)
    except Exception:
        _log.warning("公開中のグラフの世代を読めませんでした（全体の組み直しへ戻ります）: world=%s", world, exc_info=True)
        return "graph_unreachable"
    return check(world, active)


def reflect(world: str, docs: list, *, row: ReplaceRow) -> tuple[int, int]:
    """作り直した文書 `docs`（`[(rel, 原本の Path)]`）の言及の線と Document ノードだけを、公開中のグラフの世代の中で差し替え、`(ノード数, 線の数)` を返す。
    控えが使えない・公開中の世代が途中で変わったときは `IndexUnusable`（グラフは前のまま）。
    守ること: 呼び出し元が資料フォルダの lock を持っている。
    """
    active = world_neo4j_mention.read_active(world)
    reason = check(world, active)
    if reason is not None:
        raise IndexUnusable(reason)
    from .graph import project_boundaries
    settings = resolve_settings.load(world)
    with project_boundaries(settings.get("corrections", {}).get("boundaries", ())):
        nodes, edges = graph.doc_mentions(worlds.world_dir(world), world, [(rp, rel) for rel, rp in docs],
                                            lambda top: load_top(world, active, top))
    edges = folder_corrections.keep_edges(edges, settings)
    try:
        return world_neo4j_mention.swap_doc_mentions(world, active, [rel for rel, _rp in docs], nodes, edges, row=row)
    except world_neo4j_mention.MentionGraphStale as e:
        raise IndexUnusable(str(e)) from e

