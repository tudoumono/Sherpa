"""検索の対象の選び方（範囲）の値。「未選択」「全体」「部分選択」を別の値として持つ。

- 未選択＝空（`[]`・`None`・未指定）。共有資料を一切見ない。指定の漏れはここに倒れる。
- 全体＝`ALL`（明示の値だけ）。共有資料の全体を見る。
- 部分選択＝フォルダ prefix の list（選んだ範囲だけ）。
設計: docs/design/scope.md「範囲の 3 つの値」
循環 import を避けるため、このモジュールは他の sherpa モジュールを import しない。
"""
from __future__ import annotations

SOURCE_ALL = "all"
SOURCE_EXPLICIT = "explicit"
SOURCE_NONE = "none"


class AllScope:
    """「全体」の印（`ALL` の 1 つだけ）。list ではなく、`list(ALL)`・for の走査は空になる（取り違えても見ない側に倒れる）。"""

    __slots__ = ()
    _inst = None

    def __new__(cls):
        if cls._inst is None:
            cls._inst = super().__new__(cls)
        return cls._inst

    def __iter__(self):
        return iter(())

    def __bool__(self) -> bool:
        return True

    def __repr__(self) -> str:
        return "ALL"

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return (AllScope, ())


ALL = AllScope()


def is_all(scope_paths) -> bool:
    return isinstance(scope_paths, AllScope)


def _norm(sp) -> str:
    return (sp or "").strip().strip("/") if isinstance(sp, str) else ""


def normalize(scope_paths):
    """`ALL` はそのまま、それ以外は strip・空除去・重複排除（順序保持）した list。空 list＝未選択。"""
    if is_all(scope_paths):
        return ALL
    out: list = []
    for s in (_norm(x) for x in (scope_paths or [])):
        if s and s not in out:
            out.append(s)
    return out


def is_none(scope_paths) -> bool:
    """未選択か（`ALL` でなく、正規化後に 1 つも残らない）。"""
    return not is_all(scope_paths) and not normalize(scope_paths)


def source_of(scope_paths) -> str:
    if is_all(scope_paths):
        return SOURCE_ALL
    return SOURCE_EXPLICIT if normalize(scope_paths) else SOURCE_NONE


def from_wire(scope_paths, scope_all) -> object:
    """API・保存値から値を作る。`scope_all` が真なら全体（フォルダの指定と併用は呼び出し側が 422 にする）。"""
    if scope_all:
        return ALL
    return normalize(scope_paths)


def to_wire(scope_paths) -> dict:
    """保存・送信用の `{"scope_paths": [...], "scope_all": bool}`。"""
    if is_all(scope_paths):
        return {"scope_paths": [], "scope_all": True}
    return {"scope_paths": normalize(scope_paths), "scope_all": False}


def from_meta(scope_meta) -> object:
    """会話の範囲の記録（`answer.scope`・`source`）から値を戻す。`source` が無い記録は部分選択か未選択として読む（全体にはしない）。"""
    sm = scope_meta or {}
    if sm.get("source") == SOURCE_ALL:
        return ALL
    return normalize(sm.get("scope_paths"))


def key(scope_paths):
    """鍵・JSON に載せる形（全体は文字列 `"*"`・それ以外は正規化した list）。"""
    return "*" if is_all(scope_paths) else normalize(scope_paths)


def prefixes_or_none(scope_paths):
    """台帳・走査へ「この prefix の配下だけ」と頼む形。全体は `None`（絞らない）・それ以外は正規化した list。"""
    return None if is_all(scope_paths) else normalize(scope_paths)


_NONE_PREFIX = "\x00"  # どのパスにも当たらない prefix（未選択）


def prefix_param(scope_prefixes) -> list:
    """Cypher の `$prefixes` へ渡す形。全体は空（絞らない）・未選択はどのパスにも当たらない prefix・部分選択は正規化した list。"""
    if is_all(scope_prefixes):
        return []
    return normalize(scope_prefixes) or [_NONE_PREFIX]
