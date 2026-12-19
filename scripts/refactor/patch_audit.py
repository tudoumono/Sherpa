#!/usr/bin/env python3
"""テストの差し替えが、分割・付け替えの後も効いているかを確かめる道具。

pytest のプラグインとして読ませると、対象のモジュール（既定は `sherpa.es.*`）の名前を差し替えた所で、
差し替えた関数が実際に呼ばれたかを記録する。見る差し替えは `monkeypatch.setattr`・`mock.patch("文字列")`・
`mock.patch.object`。前と後で 1 回ずつ流し、両方向の違い（前は効いていたのに後で効かない／後で新しく効くようになった）を出す。

  PATCH_AUDIT_OUT=before.json python -m pytest -p scripts.refactor.patch_audit tests/unit -q     # 前（リポジトリ直下で実行）
  PATCH_AUDIT_OUT=after.json  python -m pytest -p scripts.refactor.patch_audit tests/unit -q     # 後
  python scripts/refactor/patch_audit.py --diff before.json after.json

対象のモジュールは `PATCH_AUDIT_MODULES`（カンマ区切りの前方一致）で変えられる。定数の差し替えは呼ばれないので、
差し替えた先（名前を置き場所へ回す入口 `sherpa/module_entrance.py` なら、転送先の置き場所のモジュール）と名前の組を記録して比べる。
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import sys
from collections.abc import Callable

_PREFIXES = tuple(p for p in os.environ.get("PATCH_AUDIT_MODULES", "sherpa.es.").split(",") if p)
_records: list[dict] = []
_current = {"test": ""}
_UNSET = object()


def _in_scope(module_name: str) -> bool:
    return any(module_name == p or module_name.startswith(p) for p in _PREFIXES)


def _counting(value, record: dict):
    """呼ばれたら記録に印を付ける包み。"""
    def wrapper(*args, **kwargs):
        record["called"] = True
        return value(*args, **kwargs)
    return wrapper


def _resolved(module, module_name: str, name: str) -> str:
    """差し替えが実際に届くモジュールの名前（入口の転送する名前なら置き場所のモジュール）。"""
    forward = vars(type(module)).get(name) if module is not None else None
    owner = getattr(forward, "owner", None)
    return owner if isinstance(owner, str) else module_name


def _module_or_none(module_name: str):
    try:
        return importlib.import_module(module_name)
    except Exception:
        return None


def _new_record(module, module_name: str, name: str, kind: str, via: str) -> dict:
    record = {"test": _current["test"], "module": module_name, "resolved": _resolved(module, module_name, name),
              "name": name, "kind": kind, "called": False, "via": via}
    _records.append(record)
    return record


def _watch(module, module_name: str, name: str, value):
    """対象の差し替えを記録し、関数なら呼ばれたかを数える包みに替えた値を返す。"""
    kind = "func" if inspect.isfunction(value) or inspect.ismethod(value) else "other"
    record = _new_record(module, module_name, name, kind, "monkeypatch")
    return _counting(value, record) if kind == "func" else value


def _mock_called(value) -> bool | None:
    """mock の値なら呼ばれたか、mock でなければ None。"""
    from unittest import mock

    target = value.mock if inspect.isfunction(value) and isinstance(getattr(value, "mock", None), mock.NonCallableMock) else value
    if isinstance(target, mock.NonCallableMock):
        return bool(target.called) if callable(target) else None
    return None


def _install_monkeypatch() -> Callable[[], None]:
    from _pytest.monkeypatch import MonkeyPatch

    original = MonkeyPatch.setattr

    def setattr_(self, target, name=_UNSET, value=_UNSET, raising=True):
        if value is _UNSET:                                       # setattr("pkg.mod.name", value) の形
            if isinstance(target, str):
                module_name, _, attr = target.rpartition(".")
                if _in_scope(module_name):
                    name = _watch(_module_or_none(module_name), module_name, attr, name)
            return original(self, target, name, raising=raising)
        if inspect.ismodule(target) and isinstance(name, str) and _in_scope(target.__name__):
            value = _watch(target, target.__name__, name, value)
        return original(self, target, name, value, raising=raising)

    MonkeyPatch.setattr = setattr_
    return lambda: setattr(MonkeyPatch, "setattr", original)


def _install_mock() -> Callable[[], None]:
    """`mock.patch("文字列")`・`mock.patch.object`（どちらも `_patch`）の差し替えを記録する。"""
    from unittest import mock

    enter, exit_ = mock._patch.__enter__, mock._patch.__exit__

    def __enter__(self):
        target = self.getter()
        if not (inspect.ismodule(target) and isinstance(self.attribute, str) and _in_scope(target.__name__)):
            return enter(self)
        given = self.new
        record = _new_record(target, target.__name__, self.attribute, "other", "mock")
        if inspect.isfunction(given) or inspect.ismethod(given):
            record["kind"] = "func"
            self.new = _counting(given, record)
        try:
            result = enter(self)
        finally:
            self.new = given
        value = getattr(target, self.attribute, None)
        if record["kind"] == "other" and _mock_called(value) is not None:
            record["kind"] = "func"
            self._patch_audit = (record, value)
        return result

    def __exit__(self, *exc_info):
        pending = self.__dict__.pop("_patch_audit", None)
        if pending is not None:
            record, value = pending
            record["called"] = record["called"] or bool(_mock_called(value))
        return exit_(self, *exc_info)

    mock._patch.__enter__, mock._patch.__exit__ = __enter__, __exit__

    def restore():
        mock._patch.__enter__, mock._patch.__exit__ = enter, exit_
    return restore


def install() -> Callable[[], None]:
    """差し替えの記録を始める。戻り値を呼ぶと元に戻す。"""
    undo = [_install_monkeypatch(), _install_mock()]

    def restore():
        for u in reversed(undo):
            u()
    return restore


def pytest_configure(config):
    install()


def pytest_runtest_setup(item):
    _current["test"] = item.nodeid


def pytest_sessionfinish(session):
    out = os.environ.get("PATCH_AUDIT_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(_records, f, ensure_ascii=False)


def _load(path: str) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = {}
    with open(path, encoding="utf-8") as f:
        for r in json.load(f):
            out.setdefault((r["test"], r["name"]), []).append(r)
    return out


def _called(rs: list[dict]) -> bool:
    return any(r["called"] for r in rs)


def _const_targets(rs: list[dict]) -> set[str]:
    return {r.get("resolved", r["module"]) for r in rs if r["kind"] != "func"}


def _one_way(src: dict, dst: dict) -> tuple[list, list]:
    """`src` では効いていたのに `dst` では効いていない差し替えと、`dst` の記録に無い差し替え。"""
    lost = sorted(k for k, rs in src.items() if _called(rs) and not _called(dst.get(k, [])))
    missing = sorted(k for k in src if k not in dst and k not in lost)
    return lost, missing


def diff(before_path: str, after_path: str) -> int:
    """前後の記録を両方向で比べる。違いがあれば 1。"""
    before, after = _load(before_path), _load(after_path)
    lost, missing = _one_way(before, after)
    gained, added = _one_way(after, before)
    moved = sorted(k for k in set(before) & set(after) if _const_targets(before[k]) != _const_targets(after[k]))
    funcs = sum(1 for rs in before.values() for r in rs if r["kind"] == "func")
    print(f"前: 差し替え {sum(len(v) for v in before.values())} 件（関数 {funcs} 件）／後: {sum(len(v) for v in after.values())} 件")
    for label, keys in (("効かなくなった差し替え", lost), ("後の記録に無い差し替え", missing),
                        ("新しく効くようになった差し替え", gained), ("前の記録に無い差し替え", added)):
        for test, name in keys:
            print(f"NG: {label}: {name}  {test}")
    for key in moved:
        print(f"NG: 差し替えた先が変わった定数: {key[1]}  {key[0]}  "
              f"{sorted(_const_targets(before[key]))} → {sorted(_const_targets(after[key]))}")
    print(f"前→後: 効かなくなった差し替え {len(lost)} 件・後の記録に無い差し替え {len(missing)} 件")
    print(f"後→前: 新しく効くようになった差し替え {len(gained)} 件・前の記録に無い差し替え {len(added)} 件")
    print(f"差し替えた先が変わった定数 {len(moved)} 件")
    return 1 if lost or missing or gained or added or moved else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diff", nargs=2, metavar=("BEFORE", "AFTER"), required=True, help="前と後の記録")
    args = parser.parse_args(argv)
    return diff(*args.diff)


if __name__ == "__main__":
    sys.exit(main())
