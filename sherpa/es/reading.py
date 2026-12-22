"""1 回の検索のまとまりが、最初から最後まで 1 つの物理索引だけへ要求を送るようにする。
設計: docs/design/rag.md「1 回の検索は 1 つの索引だけを見る」
"""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar

from . import base, indices

# 今のまとまりが world ごとに覚えた {"name": 送り先の索引名, "failed": 要求が失敗した印}。まとまりの外は None
_group: ContextVar[dict | None] = ContextVar("sherpa_es_reading_group", default=None)


def _entry(world: str, group: dict) -> dict:
    """まとまりの中で world の送り先を返す。まだ無ければ別名の指す先を 1 回だけ確かめて覚える（指す先がちょうど 1 つなら物理索引・それ以外は別名のまま）。"""
    ent = group.get(world)
    if ent is None:
        targets = indices._alias_targets(world)
        name = targets[0] if isinstance(targets, list) and len(targets) == 1 else base._index(world)
        ent = group[world] = {"name": name, "failed": False,
                              "resolved": isinstance(targets, list) and len(targets) <= 1}
    return ent


def _swapped(group: dict) -> bool:
    """まとまりをやり直すべき world があるか。別名を読めない world は含めない。
    物理索引を覚えた world: 失敗した要求があり、別名の今の指す先が覚えた索引と違う。
    別名の名前のまま覚えた world: 終わりに別名がちょうど 1 つの物理索引を指している（途中で別名の形へ切り替わっても要求は失敗しない）。
    """
    for world, ent in group.items():
        logical = ent["name"] == base._index(world)
        if not logical and not ent["failed"]:
            continue
        targets = indices._alias_targets(world)
        if not isinstance(targets, list):
            continue
        if len(targets) == 1 if logical else targets != [ent["name"]]:
            return True
    return False


def one_index(world: str, fn: Callable):
    """`fn()` を 1 回の検索のまとまりとして走らせて戻り値を返す。外側のまとまりがあれば何もしない（外側が持ち主）。
    ① 新しいまとまりで `fn()` を呼ぶ ② 送り先が途中で切り替わっていたら（`_swapped`）、最初から 1 回だけやり直す（3 回目はしない）。
    """
    if _group.get() is not None:
        return fn()
    for attempt in (1, 2):
        group: dict = {}
        token = _group.set(group)
        try:
            out = fn()
        finally:
            _group.reset(token)
        if attempt == 2 or not _swapped(group):
            return out


def index_req(world: str, method: str, suffix: str, body=None, **kw):
    """`/{索引}{suffix}` へ要求を送る。まとまりの中は覚えた索引へ、外は別名へ。まとまりの中の失敗は印を付けて送出し直す。"""
    group = _group.get()
    if group is None:
        return base._req(method, f"/{base._index(world)}{suffix}", body, **kw)
    ent = _entry(world, group)
    try:
        return base._req(method, f"/{ent['name']}{suffix}", body, **kw)
    except Exception:
        ent["failed"] = True
        raise


def index_meta_read(world: str, *, timeout: float | None = None) -> tuple[dict | None, bool]:
    """`indices._index_meta_read` と同じ `(メタ, 読めなかったか)`。まとまりの中は覚えた索引から読み、メタが `None` なら失敗の印を付ける。"""
    options = {} if timeout is None else {"timeout": timeout}
    group = _group.get()
    if group is None:
        return indices._index_meta_read(world, **options)
    ent = _entry(world, group)
    if "verified_meta" in ent:
        return ent["verified_meta"], False
    if ent["name"] == base._index(world):
        res = indices._index_meta_read(world, **options)
    else:
        res = indices._index_meta_read(world, ent["name"], **options)
    if res[0] is None:
        ent["failed"] = True
    return res


def published_search(world, run):
    """公開中の原本と同じ署名の物理索引だけを検索する。"""
    from ..publication import binding

    def checked():
        record = binding.current(world)
        if record and record.get("sig"):
            ent = _entry(world, _group.get())
            if not ent["resolved"]:
                return [], "es_query_failed"
            if "verified_meta" not in ent:
                meta, failed = index_meta_read(world)
                if failed or not meta or meta.get("content_sig") != record["sig"]:
                    return [], "es_query_failed"
                ent["verified_meta"] = meta
            if ent["verified_meta"].get("content_sig") != record["sig"]:
                return [], "es_query_failed"
        return run()

    return one_index(world, checked)
