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
        self.reason = ""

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
    from sherpa import path_rules, worlds
    from sherpa.ingest import resolve_settings, source_scan
    from . import state

    from .manifest import digest

    if slot.get("status") != "ready":
        return None, "検索データの公開が完了していません。登録フォルダで公開状態を確認してください。"
    if not slot.get("sig") or not slot.get("access"):
        return None, "公開時の原本または読み取り条件の記録がありません。移行元の公開記録を確認してください。"
    try:
        root = worlds.world_dir(world)
        if not root:
            return None, "登録フォルダを開けません。参照先と読み取り権限を確認してください。"
        st = root.stat()
        access = digest([str(root.resolve()), st.st_dev, st.st_ino, path_rules.snapshot_env(world)])
        if access != slot["access"]:
            return None, "公開時とフォルダの場所・識別情報または除外設定が異なります。復元先と除外設定を確認してください。"
        with worlds.pin_world_root(world, root):
            scan = source_scan._scan_walk(root)
            if not scan.walk.complete:
                return None, "原本の一覧を最後まで取得できません。フォルダの接続と読み取り権限を確認してください。"
            resolve = resolve_settings.signature_of(world)
            if source_scan._sig(scan.parts, resolve) == slot["sig"]:
                return frozenset(), ""
            previous = state.files(world, slot)
            if not previous:
                return None, "原本の状態が変わり、公開時のファイル一覧がないため個別に照合できません。"
            return _difference(previous, scan.parts, resolve, slot["sig"])
    except Exception:
        return None, "原本の照合中にエラーが発生しました。フォルダの読み取り権限と台帳への接続を確認してください。"


def _difference(previous, parts, resolve, expected):
    from sherpa.ingest import source_scan

    # 同じ設定で公開時の署名が再現できる場合だけ、ファイルごとの除外を許す。
    old = sorted((name, *values[:3]) for name, values in previous.items())
    if any(None in item for item in old) or source_scan._sig(old, resolve) != expected:
        return None, "現在の解析設定で公開時の記録を再現できません。解析機能の版とフォルダの解決設定を確認してください。"
    unchanged = {name for name, *stats in parts
                 if name in previous and previous[name][:3] == stats}
    if not unchanged:
        return None, "公開時とパス・更新日時・状態変更日時・サイズが一致する原本がありません。復元先を確認してください。"
    return frozenset(previous.keys() - unchanged), ""


def derived_roots(world: str):
    """Codex と grep に渡せる派生ルート（md、rag、展開先）。"""
    from sherpa import worlds

    if not available(world):
        return None
    return worlds.derived_md_dir(world), worlds.derived_rag_dir(world), worlds.archives_dir(world)
