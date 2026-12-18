"""分けたモジュールの旧の入口を、移した名前の読み書きを置き場所のモジュールへ回す形にする。

旧の名前（例 `sherpa.api`）で `名前` を読む・書く・消すと、置き場所（例 `sherpa.startup.common`）の同じ名前に届く。
名前ごとに束縛は置き場所の 1 つだけにする（入口に同じ名前を束縛しない）。
"""
from __future__ import annotations

import importlib
import sys
import types


class _Forward:
    """入口の 1 つの名前。値は持たず、読み・書き・削除を置き場所のモジュールの同じ名前へ回す。
    守ること: 読み・書き・削除の 3 つを持つ属性（data descriptor）にする。差し替えの道具は、これがあるときだけ
    「元の値を書き戻す」形で戻す（無いと「名前を消す」形で戻し、置き場所の名前が消える）。"""

    __slots__ = ("owner", "name")

    def __init__(self, owner: str, name: str):
        self.owner, self.name = owner, name

    def __get__(self, instance, owner_type=None):
        if instance is None:
            return self
        try:
            return getattr(sys.modules[self.owner], self.name)
        except AttributeError:
            raise AttributeError(f"module {instance.__name__!r} has no attribute {self.name!r}") from None

    def __set__(self, instance, value) -> None:
        setattr(sys.modules[self.owner], self.name, value)

    def __delete__(self, instance) -> None:
        delattr(sys.modules[self.owner], self.name)


def install(module_name: str, package: str, owners: dict[str, str]) -> None:
    """`module_name` のモジュールを入口にする。`owners` は「名前 → `package` の下のモジュール名」。
    守ること: 入口のモジュール自身に `owners` の名前を束縛しない（読むと古い値が返るため。束縛があれば例外）。"""
    module = sys.modules[module_name]
    stale = sorted(set(owners) & set(vars(module)))
    if stale:
        raise ImportError(f"{module_name}: 置き場所へ回す名前が入口にも束縛されている: {stale}")
    for sub in dict.fromkeys(owners.values()):
        importlib.import_module(f"{package}.{sub}")

    def present() -> list[str]:
        return [name for name, sub in owners.items() if name in vars(sys.modules[f"{package}.{sub}"])]

    def __dir__(self):
        return sorted(set(vars(self)) | set(present()))

    forwards = {name: _Forward(f"{package}.{sub}", name) for name, sub in owners.items()}
    module.__class__ = type("Entrance", (types.ModuleType,),
                            {"entrance_owners": owners, "__dir__": __dir__, **forwards})


def owners_of(module: types.ModuleType) -> dict[str, str]:
    """入口のモジュールが回している「名前 → 置き場所のモジュール名」。入口でなければ空。"""
    return dict(getattr(type(module), "entrance_owners", {}))
