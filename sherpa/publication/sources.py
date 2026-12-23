"""原本は常に現在の登録先を読む。検索用の派生物は原本の確認が取れたときだけ使う。"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar

from . import binding


_PENDING = object()


class _Check:
    def __init__(self, world, record):
        self.world = world
        self.record = record
        self.lock = threading.Lock()
        self.result = _PENDING
        self.graph_result = _PENDING
        self.reason = ""
        self.verified = frozenset()
        self.direct = False

    def excluded(self):
        with self.lock:
            if self.result is _PENDING:
                self.result, self.reason = _excluded(self.world, self.record)
            return self.result


_check: ContextVar[_Check | None] = ContextVar("publication_source_check", default=None)


@contextmanager
def checking(world):
    """同じ検索・回答で使う走査結果を、同じ公開先の読み取りに限って共有する。"""
    record = binding.current(world)
    previous = _check.get()
    if not record or (previous and previous.world == world and previous.record is record):
        yield
        return
    token = _check.set(_Check(world, record))
    try:
        yield
    finally:
        _check.reset(token)


@contextmanager
def originals_only(world):
    """個別のグラフ更新では、公開時と異なる原本に旧派生物を混ぜない。"""
    check = _Check(world, binding.current(world))
    check.result = None
    check.direct = True
    check.reason = "検索データを利用できないため、現在の原本だけを確認します。"
    token = _check.set(check)
    try:
        yield
    finally:
        _check.reset(token)


def in_direct_mode():
    check = _check.get()
    return bool(check and check.direct)


def direct_only(world: str) -> bool:
    check = _check.get()
    return bool(check and check.direct and check.world == world)


def verified_documents(world: str) -> frozenset[str]:
    """公開時と異なる資料があるとき、照合済みの原本だけを個別検索に使う。"""
    check = _check.get()
    return check.verified if check and excluded(world) else frozenset()


def document_available(world, doc_id):
    """木全体を開放せず、公開時から一致する資料だけを個別に許可する。"""
    excluded_docs = excluded(world)
    if not excluded_docs:
        return excluded_docs is not None
    return doc_id in _check.get().verified


def available(world: str) -> bool:
    """読み取り中は原本の一致を確認する。構築・更新中の派生物には適用しない。"""
    return excluded(world) == frozenset()


def excluded(world: str) -> frozenset[str] | None:
    """検索対象から外す旧原本の相対パス。None は照合不能で全件を使用しない。"""
    check = _check.get()
    if check is None:
        return frozenset()
    if check.world != world or binding.current(world) is not check.record:
        return None
    return check.excluded()


def unavailable_reason(world: str) -> str:
    check = _check.get()
    if check and check.world == world and binding.current(world) is check.record and check.reason:
        return check.reason
    return "公開時の原本と現在の資料を照合できません。公開状態を確認してください。"


def _excluded(world, slot):
    from sherpa import worlds
    from sherpa.ingest import resolve_settings, source_scan
    from . import state

    from .manifest import reading_conditions

    if slot.get("status") != "ready":
        return None, "検索データの公開が完了していません。登録フォルダで公開状態を確認してください。"
    if not slot.get("sig") or not slot.get("access"):
        missing = [label for key, label in (("sig", "原本の識別情報"), ("access", "読み取り条件"))
                   if not slot.get(key)]
        return None, "公開時の" + "と".join(missing) + "の記録がありません。"
    try:
        root = worlds.world_dir(world)
        if not root:
            return None, "登録フォルダを開けません。参照先と読み取り権限を確認してください。"
        access = reading_conditions(world, root)
        if access != slot["access"]:
            return None, "公開時とフォルダの場所・識別情報または除外設定が異なります。復元先と除外設定を確認してください。"
        with worlds.pin_world_root(world, root):
            scan = source_scan._scan_walk(root)
            if not scan.walk.complete:
                return None, "原本の一覧を最後まで取得できません。フォルダの接続と読み取り権限を確認してください。"
            resolve = resolve_settings.signature_of(world)
            expected = slot.get("verified_source_sig", slot["sig"])
            if source_scan._sig(scan.parts, resolve) == expected:
                return frozenset(), ""
            previous = state.files(world, slot)
            if not previous:
                return None, "原本の状態が変わり、公開時のファイル一覧がないため個別に照合できません。"
            diff, reason = _difference(root, previous, scan.parts, resolve, expected)
            check = _check.get()
            if diff and check and check.record is slot:
                check.verified = frozenset(previous.keys() - diff)
            return diff, reason
    except Exception:
        return None, "原本の照合中にエラーが発生しました。フォルダの読み取り権限と台帳への接続を確認してください。"


def _difference(root, previous, parts, resolve, expected):
    from .manifest import matches_settings

    if not matches_settings(previous, resolve, expected):
        return None, "現在の解析設定で公開時の記録を再現できません。解析機能の版とフォルダの解決設定を確認してください。"
    unchanged = set()
    candidates = []
    for name, *stats in parts:
        old = previous.get(name)
        if not old:
            continue
        if old[:3] == stats:
            unchanged.add(name)
        elif len(old) == 4 and old[3] and stats[2] == old[2] and None not in stats:
            candidates.append((name, stats, old[3]))
    if candidates:
        unchanged.update(_matching_contents(root, candidates))
    if not unchanged:
        return None, "公開時と同じと確認できた原本がありません。復元先と原本の再照合の可否を確認してください。"
    return frozenset(previous.keys() - unchanged), ""


def _matching_contents(root, candidates):
    """日時だけが異なる少数の原本を照合する。大量の復元は管理者の再照合で扱う。"""
    from fastapi import HTTPException
    from .manifest import _hash

    if len(candidates) > 32 or sum(stats[2] for _, stats, _ in candidates) > 8 * 1024 * 1024:
        return
    for name, stats, digest in candidates:
        try:
            if _hash(root, name, stats) == digest:
                yield name
        except (OSError, HTTPException):
            continue


def derived_roots(world: str):
    """Codex と grep に渡せる派生ルート（md、rag、展開先）。"""
    from sherpa import worlds

    if not available(world):
        return None
    return worlds.derived_md_dir(world), worlds.derived_rag_dir(world), worlds.archives_dir(world)


def graph_excluded(world):
    """直接再構築した現行世代の照合結果は Neo4j の読み取りだけに使う。"""
    check = _check.get()
    if not check or check.world != world or binding.current(world) is not check.record:
        return excluded(world)
    if check.direct or not check.record or check.record.get("graph_pending"):
        return None
    if not check.record.get("graph_source"):
        return excluded(world)
    from sherpa import graph_connection

    from . import graph_sources
    with check.lock:
        if check.graph_result is _PENDING:
            try:
                check.graph_result = frozenset() if graph_sources.matches(world, check.record, graph_connection.open_driver) else None
            except Exception:
                check.graph_result = None
        return check.graph_result
