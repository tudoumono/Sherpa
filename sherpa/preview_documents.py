"""資料一覧の台帳キャッシュとフォルダ走査。"""
from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path
from typing import NamedTuple

from . import corpus_docs, doc_ledger, scope_infer as si, store, worlds
from .ingest import importance, text_kind


_NOTE_LIST_PENDING = "まだ取り込みが終わっていないため、資料の一覧は取り込みのあとに出します。"

_STATE_LABELS = {"ready": "使えます", "unreadable": "読み取れません", "unknown": "状態を確認できませんでした",
                 "partial": "一部使えます"}


class _LedgerView(NamedTuple):
    """台帳から作った資料の一覧の元（`rows`＝(状態以外の行, 台帳の status)）と、その資料のフォルダ（祖先込み）。作ったあとは変えない。"""
    rows: list
    folders: frozenset


# 資料フォルダごとの台帳由来の一覧の元。鍵＝`_view_key`で、変われば作り直す。
_LEDGER_VIEW_CACHE: dict[str, tuple[tuple, _LedgerView]] = {}
LEDGER_VIEW_CACHE_MAX_WORLDS = 8        # 作り置く資料フォルダの数の上限（超えたら古いものから捨てる）
LEDGER_VIEW_CACHE_MAX_ROWS = 200_000    # 作り置く行数の合計の上限（1 つでも超える資料フォルダは作り置かない）
_LEDGER_VIEW_LOCKS: dict[str, threading.Lock] = {}
_LEDGER_VIEW_LOCKS_GUARD = threading.Lock()


def _world_lock(locks: dict, world: str) -> threading.Lock:
    with _LEDGER_VIEW_LOCKS_GUARD:
        return locks.setdefault(world, threading.Lock())


def _cache_ledger_view(world: str, stamp: tuple, view: _LedgerView) -> None:
    """作り置きに入れる。資料フォルダの数と行数の合計が上限を超えるときは、古いものから捨てる。"""
    with _LEDGER_VIEW_LOCKS_GUARD:
        _LEDGER_VIEW_CACHE.pop(world, None)
        if len(view.rows) > LEDGER_VIEW_CACHE_MAX_ROWS:
            return
        _LEDGER_VIEW_CACHE[world] = (stamp, view)
        while (len(_LEDGER_VIEW_CACHE) > LEDGER_VIEW_CACHE_MAX_WORLDS
               or sum(len(v.rows) for _, v in _LEDGER_VIEW_CACHE.values()) > LEDGER_VIEW_CACHE_MAX_ROWS):
            _LEDGER_VIEW_CACHE.pop(next(iter(_LEDGER_VIEW_CACHE)))


def _with_ancestors(folders) -> frozenset:
    """フォルダの rel_path 群 → 祖先を含む集合（root 直下の `""` は含めない）。"""
    out: set[str] = set()
    for f in folders:
        while f and f not in out:
            out.add(f)
            f = f.rpartition("/")[0]
    return frozenset(out)


def _ledger_row_view(r: dict) -> tuple[dict, str | None]:
    """台帳の 1 行 → (状態以外の画面の行, 台帳の status)。範囲メタは名前から導く。派生 MD があれば読み取り方法の要約（`provenance`）を付ける。"""
    name = r["name"]
    meta = si.rel_scope_meta(name)
    out = {"name": name, "doctype": r.get("doctype"), "branch": r.get("branch"), "analyzer": None,
           "top_scope": meta["top_scope"], "phase": meta["phase"], "category": meta["category"],
           "folder": "/".join(name.split("/")[:-1])}
    prov = corpus_docs.provenance_summary(r.get("md_path"))
    if prov:
        out["provenance"] = prov
    return out, r.get("status")


def _read_ledger_view(world: str) -> _LedgerView | None:
    """台帳の全行から一覧の元を作る。台帳が空なら None。秘匿名と重要度の設定ファイルは出さない。"""
    with store.world_swap_lock_shared(world, timeout_ms=doc_ledger.SWAP_LOCK_WAIT_MS):
        total, ledger = store.count_and_list_documents(world, limit=None)
    if total == 0:
        return None
    rows = [_ledger_row_view(r) for r in ledger
            if not text_kind.is_sensitive_doc_id(r["name"]) and not importance.is_importance_control_path(r["name"])]
    return _LedgerView(rows, _with_ancestors({row["folder"] for row, _ in rows}))


def _view_key(world: str) -> tuple:
    """台帳ビューの鍵＝(台帳の変更印, 最新の取り込みの記録の id と状態)。"""
    latest = store.get_latest_run_summary(world) or {}
    return store.ledger_stamp(world), (latest.get("id"), latest.get("status"))


def _ledger_view(world: str) -> _LedgerView | None:
    """台帳があれば資料フォルダごとに 1 回だけ作って使い回し、台帳か最新の取り込みの記録が変わったら作り直す。台帳が空なら None。
    ① 鍵（`_view_key`）を引く（引けない→キャッシュせず作る） ② 同じ鍵のキャッシュがあれば返す ③ 無ければ資料フォルダごとのロックで 1 本だけ、鍵を引き直してから作る。
    守ること: 鍵は台帳の全件読みより先に引く（古い鍵に新しい中身が付くのは許すが、逆は許さない）。
    """
    try:
        stamp = _view_key(world)
    except Exception:
        _LEDGER_VIEW_CACHE.pop(world, None)
        return _read_ledger_view(world)
    if not stamp[0][0]:
        _LEDGER_VIEW_CACHE.pop(world, None)
        return None
    hit = _LEDGER_VIEW_CACHE.get(world)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    with _world_lock(_LEDGER_VIEW_LOCKS, world):
        try:
            stamp = _view_key(world)
        except Exception:
            _LEDGER_VIEW_CACHE.pop(world, None)
            return _read_ledger_view(world)
        if not stamp[0][0]:
            _LEDGER_VIEW_CACHE.pop(world, None)
            return None
        hit = _LEDGER_VIEW_CACHE.get(world)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        view = _read_ledger_view(world)
        if view is None:
            _LEDGER_VIEW_CACHE.pop(world, None)
            return None
        _cache_ledger_view(world, stamp, view)
        return view


def _row_with_state(row: dict, status: str | None, blocked) -> dict:
    """台帳の status と直近の取り込みの blocked（`{doc: reason}`・確認できなければ None）から、画面の行の `state`／`label`／`reason` を決める。
    確認できないときは、ソース枝の indexed を「状態を確認できませんでした」にする（黙って「使えます」にしない）。
    台帳の status が `partial`（「ファイルの状態を更新」で足した行）は、取り込みの記録によらず「一部使えます」。
    """
    if status == "partial":
        return {**row, "state": "partial", "label": _STATE_LABELS["partial"], "reason": None}
    state, reason = ("unreadable" if status == "unreadable" else "ready"), None
    if blocked is None:
        if row["branch"] == "source" and status == "indexed":
            state = "unknown"
    else:
        reason = blocked.get(row["name"])
        if reason:
            state = "unreadable"
    return {**row, "state": state, "label": _STATE_LABELS[state], "reason": reason}


def _preview_documents(world: str, root) -> tuple[list, frozenset, str | None]:
    """画面の資料の一覧と、その資料のフォルダ、一覧を出せない理由。
    台帳があれば台帳だけから出す（資料フォルダは歩かない）。台帳が空（一度も取り込んでいない）ときだけ、期限つきで資料フォルダを歩いて分類する。
    期限を超えたときは一覧を空にして理由（平文）を返す。
    """
    view = _ledger_view(world)
    if view is not None:
        blocked = corpus_docs.last_run_blocked_docs(world)
        return [_row_with_state(row, status, blocked) for row, status in view.rows], view.folders, None
    if not root:
        return [], frozenset(), None
    try:
        files = list(si.safe_files(root, deadline=si.user_op_deadline(), also=worlds.archives_dir(world)))
    except si.ScopeWalkDeadlineExceeded:
        return [], frozenset(), _NOTE_LIST_PENDING
    docs = doc_ledger.preview_documents(world, root=root, files=files)
    return docs, _with_ancestors({d["folder"] for d in docs}), None


FOLDERS_MAX = 5000  # 資料の画面のツリーに出すフォルダの上限（超えたら `folders_truncated`）
_DEADLINE_CHECK_ENTRIES = 256  # フォルダ内のエントリを数えながら期限を再確認する間隔


def _scan_tree(top, deadline: float, *, listing: bool, out: dict) -> bool:
    """`top` 配下を 1 回歩き、フォルダ（`listing` のとき）を `out` に足す。期限を超えたら歩くのをやめて False（歩き終えたら True）。
    シンボリックリンクは辿らない・版管理の記録のフォルダには入らない・読めないフォルダは飛ばす。
    フォルダの一覧には名前が `.` で始まるフォルダとその配下を出さない。
    """
    top = Path(top)
    try:
        if not stat.S_ISDIR(os.lstat(top).st_mode):
            return True
    except OSError:
        out["root_unreadable"] = True
        return True
    stack = [(top, True)]
    while stack:
        if time.monotonic() > deadline:
            return False
        current, listed = stack.pop()
        try:
            entries = []
            with os.scandir(current) as it:
                for i, e in enumerate(it):
                    if i and i % _DEADLINE_CHECK_ENTRIES == 0 and time.monotonic() > deadline:
                        return False
                    entries.append(e)
            entries.sort(key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    if si.is_vcs_dir_name(e.name):
                        continue
                    child_listed = listed and not e.name.startswith(".")
                    if listing and child_listed:
                        if len(out["folders"]) >= FOLDERS_MAX:
                            out["folders_truncated"] = True
                        else:
                            out["folders"].append(Path(e.path).relative_to(top).as_posix())
                    stack.append((Path(e.path), child_listed))
            except OSError:
                continue
    return True


def scan_folders(world: str, root, deadline: float) -> dict:
    """資料フォルダを 1 回歩き、フォルダの木を集める。期限を超えたらそこまでの結果を `partial=True` で返す。
    戻り値: `{"folders": 並べたフォルダ, "folders_truncated": 上限で打ち切ったか, "partial": 期限で止まったか, "root_unreadable": 読めなかったか}`。
    フォルダの木は `root` だけ（アーカイブの展開先は出さない）。
    """
    out = {"folders": [], "folders_truncated": False, "root_unreadable": False}
    complete = _scan_tree(root, deadline, listing=True, out=out)
    out["folders"] = sorted(out["folders"])
    out["partial"] = not complete or out["root_unreadable"]
    return out


# 資料フォルダごとの走査結果。鍵＝資料フォルダの世代（`sig`＋`synced_at`）。途中で止まった結果も同じ世代の間は使い回す。
_SCAN_CACHE: dict[str, tuple[tuple, dict]] = {}
_SCAN_LOCKS: dict[str, threading.Lock] = {}


def _folders(world: str, root, status: dict) -> dict:
    """`scan_folders` を世代ごとに 1 回だけ行って使い回す（`sig` が空の間と、`root` を読めなかったときは使い回さない）。
    同じ世代の走査は資料フォルダごとのロックで 1 本にする。期限は `scope_infer.user_op_deadline()`。
    """
    if not root:
        return {"folders": [], "folders_truncated": False, "partial": False, "root_unreadable": False}
    key = (status["sig"], status["synced_at"])
    cacheable = bool(status["sig"])
    if cacheable:
        hit = _SCAN_CACHE.get(world)
        if hit is not None and hit[0] == key:
            return hit[1]
    with _world_lock(_SCAN_LOCKS, world):
        if cacheable:
            hit = _SCAN_CACHE.get(world)
            if hit is not None and hit[0] == key:
                return hit[1]
        scan = scan_folders(world, root, si.user_op_deadline())
        if cacheable and not scan["root_unreadable"]:
            _SCAN_CACHE[world] = (key, scan)
        return scan
