#!/usr/bin/env python3
"""旧の入口の import と試験の差し替えを、入口の表の置き場所のモジュールへ書き換える。

  python scripts/refactor/shim_rewrite.py --entrance sherpa.api --dry-run

入口の表は入口のファイルから読む（転送の形は `install` の辞書・出し直しの形は `from 置き場所 import 名前`）。
書き換えるもの:
  - `import 入口`・`from 入口 import 名前` → 置き場所のモジュールの import と `モジュール.名前` の読み
    （`from 下位 import 名前` の形は作らない）
  - 試験の差し替え（`monkeypatch.setattr(入口, "名前")`・`mock.patch("入口.名前")`・`mock.patch.object(入口, "名前")`）
    → 表の値のモジュール（定義の場所ではない）
  - `入口.モジュール.名前`（入口が束縛している本物のモジュール）→ そのモジュール
書き換えずに一覧に出して止めるもの: 入口自身が持つ束縛（出し直しの束縛・定義）とその差し替え・出し直しの形の入口への差し替え・
入口のモジュールを値として使う所・読み手が束縛した名前を外から読む所・文字列の中の入口（データの値の同じ綴りは見ない）。
import の行数は増やさない（行に入らなければ `;` でつなぐ）。
"""
from __future__ import annotations

import argparse
import ast
import difflib
import importlib.util
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATHS = ("sherpa", "scripts", "eval", "tests")
SKIP_DIRS = {"__pycache__", "goldens", "node_modules", ".venv"}
_PATCH_CALLS = {"setattr", "delattr", "object", "set"}      # (対象, "名前", …) の形の差し替え
_READ_CALLS = {"getattr", "hasattr"}
_STRING_PATCH_CALLS = {"setattr", "delattr", "patch"}       # ("モジュール.名前", …) の形の差し替え
_DOTTED = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)+")


@dataclass
class Table:
    """入口の表。`owners` は名前 → (置き場所のモジュール, そこでの名前)。"""
    entrance: str
    owners: dict[str, tuple[str, str]] = field(default_factory=dict)
    modules: dict[str, str] = field(default_factory=dict)    # 入口が束縛している本物のモジュール（D）
    own: set[str] = field(default_factory=set)               # 入口自身の束縛（C）
    reexport: bool = True                                    # 出し直しの形（転送の仕掛けなし）


# --- 名前の解決 ----------------------------------------------------------------------------

_MODULE_CACHE: dict[tuple[str, str], bool] = {}


def _is_module(root: Path, dotted: str, outside: bool = False) -> bool:
    """`dotted` がモジュールか。リポジトリの外（標準ライブラリなど）は `outside` のときだけ探す。"""
    key = (str(root), dotted)
    if not all(part.isidentifier() for part in dotted.split(".")):
        return False
    if key not in _MODULE_CACHE:
        first = dotted.split(".")[0]
        if (root / first).is_dir() or (root / f"{first}.py").is_file():
            p = root / dotted.replace(".", "/")
            _MODULE_CACHE[key] = p.with_suffix(".py").is_file() or (p / "__init__.py").is_file()
        elif not outside:
            return False
        else:
            try:
                _MODULE_CACHE[key] = importlib.util.find_spec(dotted) is not None
            except (ImportError, ValueError):
                _MODULE_CACHE[key] = False
    return _MODULE_CACHE[key]


def _module_of(rel: str) -> str:
    parts = rel[: -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package_of(rel: str) -> str:
    mod = _module_of(rel)
    return mod if rel.endswith("__init__.py") else mod.rpartition(".")[0]


def _abs_from(rel: str, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    parts = _package_of(rel).split(".")
    if node.level > 1:
        parts = parts[: len(parts) - (node.level - 1)]
    return ".".join(parts + ([node.module] if node.module else []))


def _relative(rel: str, parent: str) -> str | None:
    """このファイルから `parent` を指す相対の書き方（同じ最上位のパッケージの中だけ）。"""
    mine, theirs = _package_of(rel).split("."), parent.split(".")
    if mine[0] != theirs[0]:
        return None
    common = 0
    while common < min(len(mine), len(theirs)) and mine[common] == theirs[common]:
        common += 1
    return "." * (len(mine) - common + 1) + ".".join(theirs[common:])


def _entrance_rel(root: Path, entrance: str) -> str:
    rel = entrance.replace(".", "/") + ".py"
    return rel if (root / rel).is_file() else entrance.replace(".", "/") + "/__init__.py"


# --- 入口の表 ------------------------------------------------------------------------------

def _install_call(node: ast.stmt) -> tuple[str, dict[str, str]] | None:
    """`install(__name__, "置き場所のパッケージ", {名前: 下位モジュール})` の呼び出しなら、その中身。"""
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
        return None
    call = node.value
    name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")
    if "install" not in name or len(call.args) < 3:
        return None
    pkg, table = call.args[1], call.args[2]
    if not (isinstance(pkg, ast.Constant) and isinstance(pkg.value, str) and isinstance(table, ast.Dict)):
        return None
    pairs = list(zip(table.keys, table.values))
    if not all(isinstance(k, ast.Constant) and isinstance(v, ast.Constant) for k, v in pairs):
        return None
    return pkg.value, {k.value: v.value for k, v in pairs}


def _bound_names(node: ast.stmt) -> set[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def build_table(root: Path, entrance: str, source: str | None = None, rel: str | None = None) -> Table:
    """入口のファイルの最上位の文から表を作る（読み込みはしない）。"""
    rel = rel or _entrance_rel(root, entrance)
    tree = ast.parse(source if source is not None else (root / rel).read_text(encoding="utf-8"))
    table = Table(entrance)
    bound_from: dict[str, tuple[str, str]] = {}
    for node in tree.body:
        install = _install_call(node)
        if install is not None:
            package, owners = install
            table.reexport = False
            table.owners.update({name: (f"{package}.{sub}", name) for name, sub in owners.items()})
        elif isinstance(node, ast.Import):
            for a in node.names:
                table.modules[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = _abs_from(rel, node)
            for a in node.names if base != "__future__" else []:
                if _is_module(root, f"{base}.{a.name}", outside=True):
                    table.modules[a.asname or a.name] = f"{base}.{a.name}"
                else:
                    bound_from[a.asname or a.name] = (base, a.name)
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    table.modules.pop(t.id, None)
                    bound_from.pop(t.id, None)
                    table.own.discard(t.id)
        elif not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            table.own |= _bound_names(node)
    if table.reexport:
        table.owners.update(bound_from)
    else:
        table.own |= set(bound_from)
    return table


# --- 外から読まれる束縛の索引 --------------------------------------------------------------------

def _module_aliases(root: Path, rel: str, tree: ast.AST) -> dict[str, str]:
    """ファイルの中で、モジュールに束縛された名前 → モジュール。"""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = _abs_from(rel, node)
            for a in node.names:
                if a.name != "*" and _is_module(root, f"{base}.{a.name}"):
                    out[a.asname or a.name] = f"{base}.{a.name}"
    return out


def _call_name(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


def _patch_target(call: ast.Call) -> tuple[ast.expr, str] | None:
    """`X.setattr(対象, "名前", …)` などの (対象, 名前)。"""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    if name not in _PATCH_CALLS | _READ_CALLS or len(call.args) < 2:
        return None
    arg = call.args[1]
    return (call.args[0], arg.value) if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None


def build_index(root: Path, files: dict[str, ast.AST]) -> set[tuple[str, str]]:
    """どこかのファイルが外から読んでいる (モジュール, 名前) の組。読む元のモジュールが決まらない読み
    （`M.notify.helper` のような 2 段の読み・その形の差し替え・差し替えの文字列のモジュールの次より後ろの区切り）は ("", 名前) で入れる。"""
    seen: set[tuple[str, str]] = set()

    def read(base: ast.expr, name: str, aliases: dict[str, str]) -> None:
        if isinstance(base, ast.Name) and base.id in aliases:
            seen.add((aliases[base.id], name))
        else:
            seen.add(("", name))

    for rel, tree in files.items():
        aliases = _module_aliases(root, rel, tree)
        patch_strings = {id(n.args[0]) for n in ast.walk(tree) if isinstance(n, ast.Call) and n.args and _call_name(n) in _STRING_PATCH_CALLS}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                read(node.value, node.attr, aliases)
            elif isinstance(node, ast.ImportFrom):
                base = _abs_from(rel, node)
                seen.update((base, a.name) for a in node.names)
            elif isinstance(node, ast.Call):
                hit = _patch_target(node)
                if hit:
                    read(hit[0], hit[1], aliases)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _DOTTED.fullmatch(node.value):
                parts = node.value.split(".")
                head = max((i for i in range(1, len(parts)) if _is_module(root, ".".join(parts[:i]))), default=len(parts) - 1)
                seen.add((".".join(parts[:head]), parts[head]))
                if id(node) in patch_strings:
                    seen.update(("", part) for part in parts[head + 1:])
    return seen


# --- 1 ファイルの書き換え ----------------------------------------------------------------------

def _char_col(line: str, byte_col: int) -> int:
    return len(line.encode("utf-8")[:byte_col].decode("utf-8", errors="ignore"))


def _taken_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            names.add(n.id)
        elif isinstance(n, ast.arg):
            names.add(n.arg)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
        elif isinstance(n, ast.alias):
            names.add((n.asname or n.name).split(".")[0])
        elif isinstance(n, ast.ExceptHandler) and n.name:
            names.add(n.name)
    return names


def _docstring_nodes(tree: ast.AST) -> set[int]:
    return {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}


class _Rewriter:
    """1 つの入口について、1 つのファイルの書き換え（編集の一覧と止めた所）を作る。"""

    def __init__(self, root: Path, rel: str, source: str, table: Table, index):
        self.root, self.rel, self.source, self.t, self.index = root, rel, source, table, index
        self.tree = ast.parse(source)
        self.lines = source.splitlines(keepends=True)
        self.parents = {c: n for n in ast.walk(self.tree) for c in ast.iter_child_nodes(n)}
        self.taken = _taken_names(self.tree)
        self.module = _module_of(rel)
        self.top = {a: m for a, m in _module_aliases(root, rel, ast.Module(body=[
            s for s in self.tree.body if isinstance(s, (ast.Import, ast.ImportFrom))], type_ignores=[])).items()}
        self.chosen: dict[str, str] = {}
        self.edits: dict[tuple[int, int], tuple[int, int, str]] = {}
        self.stops: list[str] = []
        self.needs: dict[int, list[tuple[str, str]]] = {}     # 文の id → [(モジュール, 束縛する名前)]
        self.removed: dict[int, set[int]] = {}               # 文の id → 外す alias の id
        self.statements: dict[int, ast.stmt] = {}
        self.new_modules: list[str] = []

    def stop(self, node: ast.AST, what: str) -> None:
        self.stops.append(f"{self.rel}:{node.lineno}: {what}")

    def _span(self, node: ast.AST) -> tuple[int, int, int, int]:
        return (node.lineno, _char_col(self.lines[node.lineno - 1], node.col_offset),
                node.end_lineno, _char_col(self.lines[node.end_lineno - 1], node.end_col_offset))

    def edit(self, node: ast.AST, text: str) -> None:
        l1, c1, l2, c2 = self._span(node)
        self.edits[(l1, c1)] = (l2, c2, text)

    def alias_for(self, module: str) -> str | None:
        if module in self.chosen:
            return self.chosen[module]
        for alias, mod in self.top.items():
            if mod == module:
                self.chosen[module] = alias
                return alias
        parent, _, last = module.rpartition(".")
        for cand in (last, f"{parent.rpartition('.')[2]}_{last}"):
            if cand not in self.taken:
                self.taken.add(cand)
                self.chosen[module] = cand
                return cand
        return None

    def need(self, stmt: ast.stmt, alias: ast.alias, module: str, bind: str, remove: bool = True) -> None:
        self.statements[id(stmt)] = stmt
        if remove:
            self.removed.setdefault(id(stmt), set()).add(id(alias))
        if (module, bind) not in self.needs.setdefault(id(stmt), []):
            self.needs[id(stmt)].append((module, bind))

    # ① 入口を束縛している import を集める
    def entrance_imports(self):
        parent, _, last = self.t.entrance.rpartition(".")
        module_aliases: dict[str, list[tuple[ast.stmt, ast.alias]]] = {}
        names: list[tuple[ast.stmt, ast.alias]] = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == self.t.entrance and a.asname:
                        module_aliases.setdefault(a.asname, []).append((node, a))
                    elif a.name == self.t.entrance:
                        self.stop(node, f"`import {a.name}`（別名なし）は書き換えない")
            elif isinstance(node, ast.ImportFrom):
                base = _abs_from(self.rel, node)
                for a in node.names:
                    if base == parent and a.name == last:
                        module_aliases.setdefault(a.asname or a.name, []).append((node, a))
                    elif base == self.t.entrance and a.name == "*":
                        self.stop(node, "`from 入口 import *` は書き換えない")
                    elif base == self.t.entrance:
                        names.append((node, a))
        return module_aliases, names

    # ② 入口をモジュールとして束縛した名前（`入口.名前` の読み・差し替え）
    def rewrite_module_alias(self, alias: str, binds: list[tuple[ast.stmt, ast.alias]]) -> None:
        uses = [n for n in ast.walk(self.tree) if isinstance(n, ast.Name) and n.id == alias]
        rebound = [n for n in uses if not isinstance(n.ctx, ast.Load)]
        if rebound:
            self.stop(rebound[0], f"入口の別名 {alias} を別の値に束縛している")
            return
        if not uses:
            self.stop(binds[0][0], f"入口の別名 {alias} を使っていない（読み込みの副作用だけの import）")
            return
        needed: list[str] = []
        ok = True
        for use in uses:
            module = self._module_alias_use(use)
            if module is None:
                ok = False
            elif module not in needed:
                needed.append(module)
        if ok and any(stmt in self.tree.body for stmt, _ in binds) and (
                (self.module, alias) in self.index() or ("", alias) in self.index()):
            self.stop(binds[0][0], f"入口の別名 {alias} を外から {self.module}.{alias} の形で読んでいる（読み手の名前空間の束縛）")
            ok = False
        for stmt, a in binds:
            self.statements[id(stmt)] = stmt
            for module in needed:
                self.need(stmt, a, module, self.chosen[module], remove=ok)

    def _module_alias_use(self, use: ast.Name) -> str | None:
        """`入口の別名` の 1 か所を書き換え、使った置き場所のモジュールを返す（止めたら None）。"""
        up = self.parents.get(use)
        if isinstance(up, ast.Attribute) and up.value is use:
            name = up.attr
            if name in self.t.modules:
                if not isinstance(up.ctx, ast.Load):
                    return self.stop(up, f"入口が束縛しているモジュール {name} を置き換えている（C）")
                return self._replace(up, self.t.modules[name], None)
            if name in self.t.owners:
                if self.t.reexport and not isinstance(up.ctx, ast.Load):
                    return self.stop(up, f"出し直しの入口の {name} への代入（C）")
                module, attr = self.t.owners[name]
                return self._replace(use if attr == name else up, module, None if attr == name else attr)
            return self.stop(up, f"入口の表に無い名前 {name}（{'C' if name in self.t.own else '不明'}）")
        if isinstance(up, ast.Call) and up.args and up.args[0] is use:
            hit = _patch_target(up)
            func = up.func.attr if isinstance(up.func, ast.Attribute) else getattr(up.func, "id", "")
            if hit is not None:
                name = hit[1]
                reading = func in _READ_CALLS
                if name in self.t.owners and (reading or not self.t.reexport) and self.t.owners[name][1] == name:
                    return self._replace(use, self.t.owners[name][0], None)
                kind = "C" if name in self.t.own or name in self.t.modules or self.t.reexport else "不明"
                return self.stop(up, f"入口の {name} の差し替え（{kind}）")
        return self.stop(use, "入口のモジュールを値として使っている")

    def _replace(self, node: ast.AST, module: str, attr: str | None) -> str | None:
        alias = self.alias_for(module)
        if alias is None:
            return self.stop(node, f"{module} の別名がファイルの中の名前とぶつかる")
        self.edit(node, alias if attr is None else f"{alias}.{attr}")
        return module

    # ③ `from 入口 import 名前` で束縛した名前
    def rewrite_name_import(self, stmt: ast.stmt, a: ast.alias) -> None:
        name, bind = a.name, a.asname or a.name
        if name in self.t.modules:
            self.need(stmt, a, self.t.modules[name], bind)
            return
        if name not in self.t.owners:
            self.stop(stmt, f"入口の表に無い名前 {name}（{'C' if name in self.t.own else '不明'}）")
            return
        module, attr = self.t.owners[name]
        uses = [n for n in ast.walk(self.tree) if isinstance(n, ast.Name) and n.id == bind]
        if any(not isinstance(n.ctx, ast.Load) for n in uses) or any(
                isinstance(n, ast.arg) and n.arg == bind for n in ast.walk(self.tree)):
            return self.stop(stmt, f"取り込んだ名前 {bind} を別の値に束縛している")
        if not uses or self._in_all(bind):
            return self.stop(stmt, f"取り込んだ名前 {bind} を出し直している（読み手の名前空間の束縛）")
        if (self.module, bind) in self.index() or ("", bind) in self.index():
            return self.stop(stmt, f"取り込んだ名前 {bind} を外から {self.module}.{bind} で読んでいる")
        alias = self.alias_for(module)
        if alias is None:
            return self.stop(stmt, f"{module} の別名がファイルの中の名前とぶつかる")
        for use in uses:
            self.edit(use, f"{alias}.{attr}")
        self.need(stmt, a, module, alias)

    def _in_all(self, name: str) -> bool:
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                return any(isinstance(e, ast.Constant) and e.value == name for e in ast.walk(node.value))
        return False

    # ④ 文字列の中の入口（差し替えの対象の文字列だけ書き換える）
    def rewrite_strings(self) -> None:
        pattern = re.compile(re.escape(self.t.entrance) + r"(?![\w])")
        docs = _docstring_nodes(self.tree)
        for node in ast.walk(self.tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)) or id(node) in docs:
                continue
            if not pattern.search(node.value):
                continue
            new = self._patch_string(node)
            if new is None:
                self.stop(node, f"文字列の中の入口: {node.value[:60]!r}")
            else:
                l1, c1, l2, c2 = self._span(node)
                text = "".join(self.lines[l1 - 1:l2])[c1:len("".join(self.lines[l1 - 1:l2 - 1])) + c2]
                self.edits[(l1, c1)] = (l2, c2, text.replace(node.value, new))

    def _patch_string(self, node: ast.Constant) -> str | None:
        up = self.parents.get(node)
        if not (isinstance(up, ast.Call) and up.args and up.args[0] is node):
            return None
        func = up.func.attr if isinstance(up.func, ast.Attribute) else getattr(up.func, "id", "")
        if func not in _STRING_PATCH_CALLS or not node.value.startswith(self.t.entrance + "."):
            return None
        head, _, tail = node.value[len(self.t.entrance) + 1:].partition(".")
        if head in self.t.modules and tail:
            return f"{self.t.modules[head]}.{tail}"
        if head in self.t.owners and not tail and not self.t.reexport and self.t.owners[head][1] == head:
            return f"{self.t.owners[head][0]}.{head}"
        return None

    # ⑤ import の文を作り直す（行数は元の文の行数まで）
    def render_imports(self) -> None:
        available = {(m, a) for a, m in self.top.items()}
        for sid, stmt in self.statements.items():
            top_level = stmt in self.tree.body
            fresh = [(m, b) for m, b in self.needs.get(sid, []) if not (top_level and (m, b) in available)]
            removed = self.removed.get(sid, set())
            if not removed and not fresh:
                continue
            if top_level:
                available |= set(fresh)
            self.new_modules += [m for m, _ in fresh]
            if not self._inplace(stmt, removed, fresh):
                self._replace_statement(stmt, self._statement_texts(stmt, removed, fresh))

    def _inplace(self, stmt: ast.stmt, removed: set[int], fresh: list[tuple[str, str]]) -> bool:
        """1 つの名前を同じ元の名前に置き換えるだけなら、その名前の所だけ書き換える（文の形と行を保つ）。"""
        if not isinstance(stmt, ast.ImportFrom) or len(removed) != 1 or not fresh:
            return False
        base = _abs_from(self.rel, stmt)
        if any(m.rpartition(".")[0] != base for m, _ in fresh):
            return False
        alias = next(a for a in stmt.names if id(a) in removed)
        self.edit(alias, ", ".join(_bind_text(m, b) for m, b in fresh))
        return True

    def _statement_texts(self, stmt: ast.stmt, removed: set[int], fresh: list[tuple[str, str]]) -> list[str]:
        out: list[str] = []
        rest = list(fresh)
        if isinstance(stmt, ast.ImportFrom):
            base = _abs_from(self.rel, stmt)
            same = [x for x in fresh if x[0].rpartition(".")[0] == base]
            rest = [x for x in fresh if x not in same]
            names: list[str] = []
            for a in stmt.names:
                if id(a) not in removed:
                    names.append(_alias_text(a))
                elif same:
                    names += [_bind_text(m, b) for m, b in same]
                    same = []
            rest += same                                    # 外す名前が無いとき（止めた所）は別の文で出す
            if names:
                out.append(f"from {'.' * stmt.level}{stmt.module or ''} import {', '.join(names)}")
        elif any(id(a) not in removed for a in stmt.names):
            out.append("import " + ", ".join(_alias_text(a) for a in stmt.names if id(a) not in removed))
        groups: dict[str, list[str]] = {}
        for module, bind in rest:
            groups.setdefault(module.rpartition(".")[0], []).append(_bind_text(module, bind))
        relative = isinstance(stmt, ast.ImportFrom) and stmt.level > 0
        for parent, items in groups.items():
            head = (_relative(self.rel, parent) if relative else None) or parent
            out.append(f"from {head} import {', '.join(items)}")
        return out

    def _replace_statement(self, stmt: ast.stmt, texts: list[str]) -> None:
        l1, c1, l2, c2 = self._span(stmt)
        inside = [self.lines[i - 1].rstrip("\n")[(c1 if i == l1 else 0):(c2 if i == l2 else None)] for i in range(l1, l2 + 1)]
        comments = [m.group(0).strip() for line in inside for m in [re.search(r"#.*$", line)] if m]
        if not texts and self._only_statement(stmt):
            texts = ["pass"]
        if not texts and not comments:
            suffix = self.lines[l2 - 1][c2:]
            if not self.lines[l1 - 1][:c1].strip() and (not suffix.strip() or suffix.strip().startswith("#")):
                self.edits[(l1, 0)] = (l2 + 1, 0, "")
                return
            after = re.match(r"\s*;\s*", suffix)          # 同じ行の `;` の前後の文は残す
            before = None if after else re.search(r"\s*;\s*$", self.lines[l1 - 1][:c1])
            start = before.start() if before else c1
            self.edits[(l1, start)] = (l2, c2 + (after.end() if after else 0), "")
            return
        budget = l2 - l1 + 1
        if len(texts) > budget:
            texts = ["; ".join(texts[: len(texts) - budget + 1])] + texts[len(texts) - budget + 1:]
        if comments:
            texts = [((texts[0] + "  ") if texts else "") + " ".join(comments)] + texts[1:]
        self.edits[(l1, c1)] = (l2, c2, ("\n" + self.lines[l1 - 1][:c1]).join(texts))

    def _only_statement(self, stmt: ast.stmt) -> bool:
        up = self.parents.get(stmt)
        return any(getattr(up, f, None) == [stmt] for f in ("body", "orelse", "finalbody"))

    def apply(self) -> str:
        starts = [0]
        for line in self.lines:
            starts.append(starts[-1] + len(line))
        text, last = self.source, None
        for (l1, c1), (l2, c2, new) in sorted(self.edits.items(), reverse=True):
            start = starts[l1 - 1] + c1
            end = starts[l2 - 1] + c2 if l2 - 1 < len(self.lines) else len(self.source)
            if last is not None and end > last:
                raise ValueError(f"{self.rel}:{l1}: 書き換えが重なった")
            text, last = text[:start] + new + text[end:], start
        return text


def _alias_text(a: ast.alias) -> str:
    return a.name + (f" as {a.asname}" if a.asname else "")


def _bind_text(module: str, bind: str) -> str:
    last = module.rpartition(".")[2]
    return last if bind == last else f"{last} as {bind}"


@dataclass
class FileResult:
    rel: str
    before: str
    after: str
    stops: list[str]
    new_modules: list[str]


def rewrite_source(root: Path, rel: str, source: str, table: Table, index) -> FileResult:
    """1 つのファイルを 1 つの入口について書き換えた結果（書き換え後が構文として壊れたら書き換えない）。"""
    if table.entrance.rpartition(".")[2] not in source:
        return FileResult(rel, source, source, [], [])
    rw = _Rewriter(root, rel, source, table, index)
    module_aliases, names = rw.entrance_imports()
    for alias, binds in module_aliases.items():
        rw.rewrite_module_alias(alias, binds)
    for stmt, a in names:
        rw.rewrite_name_import(stmt, a)
    rw.rewrite_strings()
    rw.render_imports()
    after = rw.apply()
    try:
        ast.parse(after)
    except SyntaxError as e:
        return FileResult(rel, source, source, rw.stops + [f"{rel}:{e.lineno}: 書き換えると構文が壊れる（書き換えない）"], [])
    return FileResult(rel, source, after, rw.stops, rw.new_modules)


# --- 全体 --------------------------------------------------------------------------------

def _rules(root: Path) -> dict:
    path = root / "scripts" / "ci/arch_rules.toml"
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def iter_files(root: Path, paths, skip: set[str]):
    for top in paths:
        base = root / top
        for p in sorted(base.rglob("*.py")) if base.is_dir() else []:
            rel = p.relative_to(root).as_posix()
            if not SKIP_DIRS & set(p.relative_to(root).parts) and rel not in skip:
                yield rel, p


def _export_notes(root: Path, results: list[FileResult]) -> list[str]:
    """部品の外から import することになった、部品の `__all__` に出していない下位モジュール。"""
    sys.path.insert(0, str(ROOT))
    from scripts.ci import check_sizes

    rules = _rules(root)
    comps = {name: v.get("allow", []) for name, v in rules.get("components", {}).items()}
    scan = tuple(f"{d}/" for d in rules.get("scan", check_sizes.DEFAULT_SCAN))
    notes: set[str] = set()
    for r in results:
        if not r.rel.startswith(scan):
            continue
        for module in r.new_modules:
            comp = check_sizes._component_of(module, comps)
            if comp is None or module == comp or check_sizes._inside(_module_of(r.rel), comp):
                continue
            sub = module[len(comp) + 1:].split(".")[0]
            if sub not in check_sizes._exports(root, comp):
                notes.add(f"{comp}: {sub}")
    return sorted(notes)


def run(root: Path, entrances: list[str], paths=DEFAULT_PATHS) -> tuple[list[FileResult], list[str]]:
    """入口ごとに順に書き換えた結果（ファイルの中身はまだ書かない）と、部品の `__all__` に足す必要のある下位モジュール。"""
    shims = set(_rules(root).get("shims", [])) | set(entrances)
    skip = {_entrance_rel(root, s) for s in shims} | {"sherpa/module_entrance.py"}
    sources = {rel: p.read_text(encoding="utf-8") for rel, p in iter_files(root, paths, skip)}
    original = dict(sources)
    stops: dict[str, list[str]] = {}
    new_modules: dict[str, list[str]] = {}
    for entrance in entrances:
        table = build_table(root, entrance)
        cache: dict[str, set] = {}

        def index(cache=cache):
            if "seen" not in cache:
                cache["seen"] = build_index(root, {rel: ast.parse(src) for rel, src in sources.items()})
            return cache["seen"]
        for rel in list(sources):
            res = rewrite_source(root, rel, sources[rel], table, index)
            sources[rel] = res.after
            stops.setdefault(rel, []).extend(res.stops)
            new_modules.setdefault(rel, []).extend(res.new_modules)
    results = [FileResult(rel, original[rel], sources[rel], stops[rel], new_modules[rel])
               for rel in sources if original[rel] != sources[rel] or stops[rel]]
    return results, _export_notes(root, results)


def _diff_counts(results: list[FileResult]) -> tuple[int, int, int]:
    files = plus = minus = 0
    for r in results:
        if r.before == r.after:
            continue
        files += 1
        for line in difflib.unified_diff(r.before.splitlines(), r.after.splitlines(), lineterm="", n=0):
            if line.startswith("+") and not line.startswith("+++"):
                plus += 1
            elif line.startswith("-") and not line.startswith("---"):
                minus += 1
    return files, plus, minus


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entrance", action="append", required=True, help="書き換える入口（モジュール名・複数可）")
    ap.add_argument("--root", default=str(ROOT), help="リポジトリのルート")
    ap.add_argument("--paths", nargs="*", default=list(DEFAULT_PATHS), help="書き換える場所（ルートからの相対）")
    ap.add_argument("--dry-run", action="store_true", help="差分と要約を出すだけで書かない")
    ap.add_argument("--partial", action="store_true", help="止めた所があっても、止めていない所は書く")
    args = ap.parse_args(argv)
    root = Path(args.root)
    results, notes = run(root, args.entrance, args.paths)
    stops = [s for r in results for s in r.stops]
    if args.dry_run:
        for r in results:
            sys.stdout.writelines(difflib.unified_diff(r.before.splitlines(keepends=True), r.after.splitlines(keepends=True),
                                                       f"a/{r.rel}", f"b/{r.rel}"))
    files, plus, minus = _diff_counts(results)
    print("=== 要約 ===")
    print(f"入口 {', '.join(args.entrance)}: 書き換えるファイル {files} 件・差分 -{minus} +{plus} 行・止めた所 {len(stops)} 件")
    for s in stops:
        print(f"止めた所: {s}")
    for n in notes:
        print(f"部品の __all__ に出す必要がある下位モジュール: {n}")
    if args.dry_run:
        return 1 if stops else 0
    if stops and not args.partial:
        print("NG 止めた所があるので書かなかった（人が決めてから流し直すか、--partial）")
        return 1
    for r in results:
        if r.before != r.after:
            (root / r.rel).write_text(r.after, encoding="utf-8")
    print(f"書きました: {files} 件")
    return 1 if stops else 0


if __name__ == "__main__":
    sys.exit(main())
