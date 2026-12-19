"""登録フォルダの期の引き継ぎ元と、対象から外す関係。"""
from __future__ import annotations

import hashlib
import json

from . import periods
from .periods import parent_rows


def edge_key(edge: dict) -> str:
    """両端の識別子（相対パスと要素名を含む）・方向・関係の種類で照合する。"""
    data = [edge["src"], edge["dst"], edge["type"]]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def keep_edges(edges: list, settings: dict | None) -> list:
    excluded = (settings or {}).get("corrections", {}).get("edges")
    return [e for e in edges if edge_key(e) not in excluded] if excluded else edges


def apply_parents(found, overrides: dict) -> None:
    """同じプロジェクト内で、期ごとに全適用範囲の親を差し替える。"""
    for project, changes in overrides.items():
        info = found.by_pj.get(project)
        if not info:
            raise ValueError("指定したプロジェクトがありません。補正を自動に戻してください")
        names = {r.period for r in info.parents}
        if not changes.keys() <= names or any(p is not None and p not in names for p in changes.values()):
            raise ValueError("同じプロジェクトで認識された期を選んでください")
        for row in info.parents:
            if row.period in changes:
                row.parent = changes[row.period]
                row.kind = "manual"
        _check_cycles(info.parents)


def candidates(slot, name, rows):
    """番号順で先行する期。番号が並ばないときは変更一覧で確認できる先祖だけ。"""
    if slot.order:
        return slot.order[:slot.order.index(name)]
    seen, todo = {name}, [name]
    while todo:
        current = todo.pop()
        for row in rows:
            if row.period == current and row.parent in slot.children and row.parent not in seen:
                seen.add(row.parent)
                todo.append(row.parent)
    return sorted(seen - {name})


def recognize(rels, read, changes, *, validate=True):
    """区切り・期の除外・引き継ぎ元の順で認識する。既存のプロジェクト単位の指定も保持する。"""
    found = periods.read_periods(rels, read, boundaries=changes.get("boundaries", ()), skip=changes.get("skip", ()))
    sources = changes.get("sources", {})
    remaining = set(sources)
    edited = {p.rpartition("/")[0] for p in (*sources, *changes.get("skip", ()))}
    if edited:
        for pj, info in found.by_pj.items():
            shared = [s for s in info.slots if s.path not in edited]
            if not shared or len(shared) == len(info.slots):
                continue
            slots = [s for s in found.slots.values() if s.pj == pj and s.path not in edited]
            lists = [cl for cl in found.change_lists if cl.pj == pj
                     and any(cl.path.startswith(s.path + "/") for s in shared)]
            rows = parent_rows(found.tree, slots, shared, lists, pj)
            names = {row.period for row in rows}
            info.parents = rows + [row for row in info.parents if row.period not in names]
    if validate:
        apply_parents(found, changes.get("parents", {}))
    for pj, info in found.by_pj.items():
        for slot in info.slots:
            if slot.path not in edited:
                continue
            lists = [cl for cl in found.change_lists if cl.pj == pj and cl.path.startswith(slot.path + "/")]
            slot.parents = parent_rows(found.tree, [slot], [slot], lists, pj)
            earlier = {name: candidates(slot, name, slot.parents) for name in slot.children
                       if f"{slot.path}/{name}" in sources}
            for row in slot.parents:
                path = f"{slot.path}/{row.period}"
                if row.parent and row.parent not in slot.children:
                    row.parent, row.kind = None, "none"
                if not validate:
                    continue
                if path in sources:
                    parent = sources[path]
                    if parent is not None and parent not in earlier[row.period]:
                        raise ValueError("同じ置き場の過去の期を指定してください")
                    remaining.discard(path)
                    row.parent, row.kind = parent, "manual"
                elif row.period in changes.get("parents", {}).get(pj, {}):
                    row.parent, row.kind = changes["parents"][pj][row.period], "manual"
            if validate:
                _check_cycles(slot.parents)
    if remaining and validate:
        raise ValueError("指定した期がありません。補正を自動に戻してください")
    return found


def _check_cycles(rows):
    parents = {}
    for row in rows:
        if row.parent is not None:
            parents.setdefault(row.period, set()).add(row.parent)
    for row in rows:
        if row.kind != "manual":
            continue
        todo, seen = list(parents.get(row.period, ())), set()
        while todo:
            name = todo.pop()
            if name == row.period:
                raise ValueError("期の引き継ぎ元が循環します")
            if name not in seen:
                seen.add(name)
                todo.extend(parents.get(name, ()))


def update(changes, change, rels, read):
    """台帳にあるサブフォルダまたは認識した期の指定を更新する。"""
    found = recognize(rels, read, changes, validate=False)
    if change.boundary:
        roots = set(changes.get("boundaries", ()))
        if change.auto:
            roots.discard(change.boundary)
        elif change.boundary in changes.get("skip", ()):
            raise ValueError("期の指定を自動に戻してからプロジェクトを分けてください")
        elif "/" not in change.boundary or change.boundary not in found.tree.dirs:
            raise ValueError("登録フォルダ直下より下のフォルダを選んでください")
        else:
            roots.add(change.boundary)
        changes["boundaries"] = sorted(roots)
    else:
        path = change.period_path
        skipped = set(changes.get("skip", ()))
        sources = changes.setdefault("sources", {})
        skipped.discard(path)
        sources.pop(path, None)
        if not change.auto:
            place, _, name = path.rpartition("/")
            slot = found.slots.get(place)
            if not slot or not slot.pj or name not in slot.children or slot not in found.by_pj[slot.pj].slots:
                raise ValueError("認識した期を選んでください")
            if change.skip:
                skipped.add(path)
            else:
                sources[path] = change.parent
        changes["skip"] = sorted(skipped)
    for key in ("boundaries", "sources", "skip"):
        if not changes.get(key):
            changes.pop(key, None)
    if not change.auto or change.boundary:
        recognize(rels, read, changes)
