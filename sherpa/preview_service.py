"""取り込み・抽出プレビュー（読み取り専用）。資料の一覧・フォルダ（`build_preview`）と、資料フォルダのグラフ
（`world_graph.build_world`）の要素・関係・件数（`build_preview_graph`）を画面が描ける形に整形する。Neo4j は使わず、書き込みもしない。
資料の一覧は取り込みの台帳から出し、台帳が空のときだけ期限つきで資料フォルダを歩く。グラフは画面が求めたときだけ組み立てる。
取り込み中・一度も完了していない資料フォルダ・資料が多い資料フォルダではグラフを組み立てず、件数は取り込みの記録から出す。
設計: docs/design/scope.md「範囲（scope）＝フォルダ部分木のフィルタ」・docs/design/rag.md「グラフ」
"""
from __future__ import annotations

import stat
import threading
from contextlib import contextmanager
from pathlib import Path
from weakref import WeakValueDictionary

from . import scope_infer as si, store, worlds
from .ingest import build_link, folder_corrections, importance, resolve_settings, world_graph_service
from .module_entrance import install as _install_entrance
from . import preview_documents as _listing
from .publication import binding

_install_entrance(__name__, "sherpa", {
    "_NOTE_LIST_PENDING": "preview_documents",
    "_STATE_LABELS": "preview_documents",
    "_LedgerView": "preview_documents",
    "_LEDGER_VIEW_CACHE": "preview_documents",
    "LEDGER_VIEW_CACHE_MAX_WORLDS": "preview_documents",
    "LEDGER_VIEW_CACHE_MAX_ROWS": "preview_documents",
    "_LEDGER_VIEW_LOCKS": "preview_documents",
    "_LEDGER_VIEW_LOCKS_GUARD": "preview_documents",
    "_world_lock": "preview_documents",
    "_cache_ledger_view": "preview_documents",
    "_with_ancestors": "preview_documents",
    "_ledger_row_view": "preview_documents",
    "_read_ledger_view": "preview_documents",
    "_view_key": "preview_documents",
    "_ledger_view": "preview_documents",
    "_row_with_state": "preview_documents",
    "_preview_documents": "preview_documents",
    "FOLDERS_MAX": "preview_documents",
    "_DEADLINE_CHECK_ENTRIES": "preview_documents",
    "_scan_tree": "preview_documents",
    "scan_folders": "preview_documents",
    "_SCAN_CACHE": "preview_documents",
    "_SCAN_LOCKS": "preview_documents",
    "_folders": "preview_documents",
    "os": "preview_documents",
    "time": "preview_documents",
    "NamedTuple": "preview_documents",
    "corpus_docs": "preview_documents",
    "doc_ledger": "preview_documents",
    "text_kind": "preview_documents",
})
del _install_entrance


def _build(world: str, *, files=None):
    """有効グラフの構築を共通入口（worker と同じ）へ委譲する。`files` は `build_effective_world` へそのまま渡す（materialize 済み list）。"""
    if not worlds.world_dir(world):
        return [], [], []
    return world_graph_service.build_effective_world(world, files=files)


def _counts(nodes, edges, *, doc_count: int) -> dict:
    """組み立てたグラフからの件数サマリ。"""
    return {
        "entities": len(nodes),
        "relations": len(edges),
        "deprecated": sum(1 for n in nodes if n.get("status", "active") == "deprecated"),
        "hidden": sum(1 for n in nodes if n.get("status", "active") == "hidden_candidate"),
        "documents": doc_count,
    }


def _preview_entities_relations(nodes, edges) -> tuple[list, list]:
    """`build_preview` の entities／relations の整形（純粋な整形部分）。"""
    by_cid = {n["cid"]: n for n in nodes}

    entities = [{
        "name": n["name"], "label": n["label"],
        "status": n.get("status", "active"), "value": n.get("value"),
        "top_scope": n.get("top_scope"), "phase": n.get("phase"), "path": n.get("path"),
        "analyzer": n.get("analyzer"),
    } for n in nodes]
    entities.sort(key=lambda e: (e["label"], e["name"]))

    relations = []
    for e in edges:
        src, dst = by_cid.get(e["src"]), by_cid.get(e["dst"])
        relations.append({
            "type": e["type"], "src": src["name"] if src else e["src"].rsplit("#", 1)[-1],
            "dst": dst["name"] if dst else e["dst"].rsplit("#", 1)[-1],
            "edge_key": folder_corrections.edge_key(e),
            "src_path": src.get("path") if src else None, "dst_path": dst.get("path") if dst else None,
            "src_label": src["label"] if src else "?", "dst_label": dst["label"] if dst else "?",
            "status": e.get("status", "active"), "doc": e.get("doc", ""),
        })
    relations.sort(key=lambda r: (r["type"], r["src"]))
    return entities, relations


# 資料フォルダと公開先ごとに同時構築をまとめ、全体の構築中の資料数も制限する。
_GRAPH_VIEW_CACHE: dict[str | tuple, dict] = {}
_GRAPH_VIEW_LOCK = threading.Lock()
_GRAPH_BUILD_LOCKS = WeakValueDictionary()
_GRAPH_BUILD_SLOTS = threading.BoundedSemaphore(2)
_GRAPH_BUDGET = threading.Condition()
_graph_building_docs = 0


def _graph_key(world):
    return (world, "B") if binding.secondary(world) else world


def _graph_build_lock(key):
    with _GRAPH_VIEW_LOCK:
        return _GRAPH_BUILD_LOCKS.setdefault(key, threading.Lock())


def forget_graph(world):
    for key in (world, (world, "B")):
        with _graph_build_lock(key), _GRAPH_VIEW_LOCK:
            _GRAPH_VIEW_CACHE.pop(key, None)


@contextmanager
def _graph_budget(count):
    global _graph_building_docs
    if count > GRAPH_PREVIEW_MAX_DOCS:
        raise _GraphTooLarge
    with _GRAPH_BUDGET:
        _GRAPH_BUDGET.wait_for(lambda: _graph_building_docs + count <= GRAPH_PREVIEW_MAX_DOCS)
        _graph_building_docs += count
    try:
        yield
    finally:
        with _GRAPH_BUDGET:
            _graph_building_docs -= count
            _GRAPH_BUDGET.notify_all()


_LOCK_PROBE_TIMEOUT_S = 5

# グラフを組み立てないときに画面へ返す理由（平文）
_NOTE_RUNNING = "取り込み中のため、要素と関係の詳細は取り込みが終わってから表示します。"
_NOTE_NOT_COMPLETED = "まだ取り込みが完了していないため、要素と関係の詳細は表示できません。取り込みが終わると表示されます。"
_NOTE_LAST_UNFINISHED = "前回の取り込みが最後まで終わっていないため、要素と関係の詳細は表示できません。取り込みが終わると表示されます。"


def _current_world_status(world: str, *, connect_timeout: float | None = None,
                          statement_timeout_ms: int | None = None) -> dict:
    """現在の資料フォルダの世代プローブ（`last_sig`／`last_synced_at`／`root_path`）。未登録（行なし）は `sig=""`。
    DB 例外は握りつぶさず呼び出し元（router）が 503 へ変換する。timeout は `store.get_world_status_row` へそのまま渡す。
    """
    row = store.get_world_status_row(world, connect_timeout=connect_timeout,
                                     statement_timeout_ms=statement_timeout_ms) or {}
    status = {"sig": row.get("last_sig") or "", "synced_at": row.get("last_synced_at"),
              "root_path": row.get("root_path")}
    if row.get("resolve_settings") or row.get("resolve_applied_sig"):
        settings = row.get("resolve_settings") or {}
        status.update(corrections=settings.get("corrections", {}),
                      correction_revision=resolve_settings.signature_material(settings),
                      pending=resolve_settings.pending(row),
                      applied_settings={**settings, "corrections": resolve_settings.applied_corrections(row)})
    return status


def _resolved_root(root_path) -> bool:
    """`root_path` が今も到達可能な実ディレクトリか（symlink は拒否）。"""
    if not root_path:
        return False
    try:
        st = Path(root_path).stat(follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _cached_view(world: str, sig: str, synced_at) -> dict | None:
    """`sig`／`synced_at` の両方が一致するキャッシュがあれば bundle dict を返す（無ければ None）。
    `sig` だけの一致では `A→""→A` の往復を見逃すため、`synced_at` との複合キーで世代を判定する。
    bundle の `files` は常に `None`（キャッシュヒット時は木を歩いていない）。
    """
    cached = _GRAPH_VIEW_CACHE.get(_graph_key(world))
    if cached and cached.get("publication") != (binding.current(world) or {}).get("id"):
        return None
    if sig and cached is not None and cached["sig"] == sig and cached["synced_at"] == synced_at:
        return {"raw_nodes": cached["raw_nodes"], "raw_edges": cached["raw_edges"],
                "raw_flags": cached["raw_flags"], "files": None, "sig": sig, "synced_at": synced_at}
    return None


class _GraphTooLarge(Exception):
    """組み立てる前の資料フォルダの列挙が、期限を超えたかファイルの件数が `GRAPH_PREVIEW_MAX_DOCS` を超えた。"""


def _build_full_view(world: str, status: dict) -> dict:
    """グラフを 1 回構築する。
    登録済みで `root_path` が到達可能なら、構築全体をその root に `pin_world_root` で固定する。戻り値 `resolved` が False の結果はキャッシュへ公開しない。
    pin 済み root から `safe_files` を 1 回だけ materialize し、構築と文書列挙で使い回す。
    """
    resolved = _resolved_root(status["root_path"])

    def _do_build():
        wd = worlds.world_dir(world)
        try:
            files = list(si.safe_files(wd, deadline=si.user_op_deadline(), also=worlds.archives_dir(world))) if wd else []
        except si.ScopeWalkDeadlineExceeded as e:
            raise _GraphTooLarge from e
        count = sum(1 for _, rel in files if not importance.is_importance_control_path(rel))
        with _graph_budget(count):
            if status.get("pending"):
                with resolve_settings.pinned(world, settings=status["applied_settings"]):
                    return files, _build(world, files=files)
            return files, _build(world, files=files)

    if resolved:
        with worlds.pin_world_root(world, status["root_path"]):
            files, (nodes, edges, flags) = _do_build()
    else:
        files, (nodes, edges, flags) = _do_build()
    return {"raw_nodes": nodes, "raw_edges": edges, "raw_flags": flags, "files": files, "resolved": resolved}


def _build_and_publish(world: str, status: dict) -> dict:
    """未キャッシュ時の構築＋（安全なら）公開。呼び出し元が対象の構築ロックを保持し、二重チェック（`_cached_view`）済みであること。
    `resolved=False` の結果と `sig` が空の間は公開しない。公開直前に世代を取り直し、構築開始時から動いていなければ書く（動いていれば捨てる）。
    """
    sig, synced_at = status["sig"], status["synced_at"]
    built = _build_full_view(world, status)
    resolved = built.pop("resolved")
    if sig and resolved:
        post = _current_world_status(world, connect_timeout=_LOCK_PROBE_TIMEOUT_S,
                                     statement_timeout_ms=_LOCK_PROBE_TIMEOUT_S * 1000)
        key = _graph_key(world)
        with _GRAPH_VIEW_LOCK:
            _GRAPH_VIEW_CACHE.pop(key, None)
            if post["sig"] == sig and post["synced_at"] == synced_at:
                _GRAPH_VIEW_CACHE[key] = {
                    "sig": sig, "synced_at": synced_at, "publication": (binding.current(world) or {}).get("id"),
                    "raw_nodes": built["raw_nodes"], "raw_edges": built["raw_edges"], "raw_flags": built["raw_flags"],
                }
                while len(_GRAPH_VIEW_CACHE) > _listing.LEDGER_VIEW_CACHE_MAX_WORLDS:
                    _GRAPH_VIEW_CACHE.pop(next(iter(_GRAPH_VIEW_CACHE)))
    built["sig"], built["synced_at"] = sig, synced_at
    return built


def _get_graph_bundle(world: str) -> dict:
    """`_GRAPH_VIEW_CACHE` のヒット確認〜single-flight 構築を 1 箇所に集約する。
    戻り値は生出力（`raw_nodes`／`raw_edges`／`raw_flags`）＋`files`（実構築時のみ非 None）＋`sig`／`synced_at`。
    対象の構築ロックを取ったら status を取り直し（有限 timeout）、二重チェックしてから構築する。
    構築の直前に取り込みの実行中かと署名を確かめ直し、実行中か署名が空で組み立てないときは `{"graph_note": 理由}` だけを返す。
    """
    status = _current_world_status(world)
    sig, synced_at = status["sig"], status["synced_at"]
    hit = _cached_view(world, sig, synced_at)
    if hit is not None:
        return hit
    with _graph_build_lock(_graph_key(world)), _GRAPH_BUILD_SLOTS:
        status = _current_world_status(world, connect_timeout=_LOCK_PROBE_TIMEOUT_S,
                                       statement_timeout_ms=_LOCK_PROBE_TIMEOUT_S * 1000)
        sig, synced_at = status["sig"], status["synced_at"]
        if not sig:
            with _GRAPH_VIEW_LOCK:
                _GRAPH_VIEW_CACHE.pop(_graph_key(world), None)
        hit = _cached_view(world, sig, synced_at)  # 待機中に他スレッドが公開したかもしれない
        if hit is not None:
            return hit
        note = _running_note(world, probe_timeout=_LOCK_PROBE_TIMEOUT_S)
        if note:
            return {"graph_note": note}
        if sig:
            try:
                return _build_and_publish(world, status)
            except _GraphTooLarge:
                return {"graph_note": _NOTE_GRAPH_TOO_MANY}
    # 守ること: 時間の上限の無い照会はロックの外で行う
    return {"graph_note": _NOTE_NOT_COMPLETED if store.get_latest_published_run_summary(world) is None else _NOTE_LAST_UNFINISHED}


def _running_note(world: str, probe_timeout: float | None = None) -> str | None:
    """最新の run が queued／extracting なら「取り込み中」の理由（平文）、そうでなければ None。"""
    probe = {} if probe_timeout is None else {"connect_timeout": probe_timeout, "statement_timeout_ms": probe_timeout * 1000}
    latest = store.get_latest_run_summary(world, **probe)
    return _NOTE_RUNNING if (latest or {}).get("status") in ("queued", "extracting") else None


def _hold_graph_note(world: str, sig: str) -> str | None:
    """グラフを組み立てない理由（平文）。組み立ててよいなら None。
    取り込み中（最新の run が queued／extracting）と、署名（`sig`）が空の資料フォルダでは組み立てない。
    署名が空でも、完了した取り込みの記録があれば「前回の取り込みが最後まで終わっていない」、記録が無ければ「まだ完了していない」を返す。
    """
    note = _running_note(world)
    if note:
        return note
    if not sig:
        return _NOTE_NOT_COMPLETED if store.get_latest_published_run_summary(world) is None else _NOTE_LAST_UNFINISHED
    return None


def _recorded_counts(world: str, doc_count: int) -> dict:
    """グラフを組み立てないときの件数。要素・関係は最後に完了した取り込みの記録（`published_snapshot`）から出し、記録が無い・廃止/隠しの内訳は None（不明）。"""
    published = store.get_latest_published_run_summary(world)
    snap = (published or {}).get("published_snapshot")
    snap = snap if isinstance(snap, dict) else {}
    nodes, edges = snap.get("nodes"), snap.get("edges")
    return {"entities": nodes if isinstance(nodes, int) else None,
            "relations": edges if isinstance(edges, int) else None,
            "deprecated": None, "hidden": None, "documents": doc_count}


GRAPH_PREVIEW_MAX_DOCS = 5000  # 台帳の件数がこれを超える資料フォルダでは、要素と関係を組み立てない

_NOTE_GRAPH_TOO_MANY = "資料が多いため、要素と関係の一覧は出しません。件数は最後に完了した取り込みの記録です。"
_NOTE_GRAPH_NO_COUNT = "資料の件数を確認できなかったため、要素と関係の一覧は出しません。件数は最後に完了した取り込みの記録です。"


def build_preview(world: str | None = None) -> dict:
    """抽出プレビュー（読み取り専用）。資料の一覧・フォルダと、取り込みの記録の件数を返す。要素・関係は返さない（`build_preview_graph`）。
    資料の一覧は台帳から出し（資料フォルダの世代ごとに使い回す）、台帳が空のときだけ期限つきで資料フォルダを歩く（期限を超えたら一覧は空にして `documents_note` に理由を返す）。
    フォルダの木は期限つきの 1 回の走査で集める（止まったら `folders_partial`）。台帳の資料のフォルダは必ず木に入れる。
    `graph_note` は要素・関係を今は組み立てられない理由（取り込み中など）で、組み立てられるなら None。
    """
    world = world or worlds.default_world()
    status = _current_world_status(world)
    sig = status["sig"]
    wd = worlds.world_dir(world)
    preview_docs, doc_folders, docs_note = _listing._preview_documents(world, wd)
    auto_builds = [d["name"] for d in preview_docs if build_link.should_read(d["name"], {})]
    scan = _listing._folders(world, wd, status)
    return {"world": world, "label": worlds.world_label(world),
            "counts": _recorded_counts(world, len(preview_docs)),
            "corrections": status.get("corrections", {}), "correction_revision": status.get("correction_revision", ""),
            "settings_pending": status.get("pending", False),
            "documents": preview_docs, "documents_note": docs_note, "auto_builds": auto_builds,
            # `folders`: 資料の画面のツリー用のフォルダの一覧（資料の無いフォルダも含む）
            "folders": sorted(set(scan["folders"]) | doc_folders),
            "folders_truncated": scan["folders_truncated"], "folders_partial": scan["partial"],
            "issues": [], "entities": [], "relations": [],
            "graph_note": _hold_graph_note(world, sig)}


def build_preview_graph(world: str | None = None) -> dict:
    """資料フォルダのグラフ（要素・関係・件数）。画面が「関係を確認」を押したときだけ呼ぶ。
    取り込み中・一度も完了していない資料フォルダ・台帳の件数が `GRAPH_PREVIEW_MAX_DOCS` を超える資料フォルダ（件数を引けないときも）では
    組み立てず、`graph_note` に理由を平文で返す（要素・関係は空・件数は取り込みの記録から）。組み立てるときは `_get_graph_bundle`（世代キャッシュ）を使う。
    """
    world = world or worlds.default_world()
    sig = _current_world_status(world)["sig"]
    try:
        doc_count = store.ledger_stamp(world)[0]
    except Exception:
        doc_count = None
    note = _hold_graph_note(world, sig)
    if note is None and doc_count is None:
        note = _NOTE_GRAPH_NO_COUNT
    elif note is None and doc_count > GRAPH_PREVIEW_MAX_DOCS:
        note = _NOTE_GRAPH_TOO_MANY
    bundle = None if note else _get_graph_bundle(world)
    if bundle is not None and bundle.get("graph_note"):
        note, bundle = bundle["graph_note"], None
    if bundle is None:
        return {"world": world, "counts": _recorded_counts(world, doc_count or 0),
                "entities": [], "relations": [], "issues": [], "graph_note": note}
    entities, relations = _preview_entities_relations(bundle["raw_nodes"], bundle["raw_edges"])
    return {"world": world, "counts": _counts(bundle["raw_nodes"], bundle["raw_edges"], doc_count=doc_count),
            "entities": entities, "relations": relations, "issues": bundle["raw_flags"], "graph_note": None}
