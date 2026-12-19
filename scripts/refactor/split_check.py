#!/usr/bin/env python3
"""1 つのモジュールをパッケージへ分けた結果が「移すだけ」になっているかを確かめる（読み取りだけ）。

  python scripts/refactor/split_check.py --base <ref> --old sherpa/es_index.py --new sherpa/es

基点（`--base`）の旧ファイルと、今の新しいモジュール群（`--new` の下の .py と、旧ファイルに残っている定義）を、
最上位の名前ごとに AST で比べる。許す差は次の 2 つだけ。
  - 別のモジュールへ移った名前の読み方: `名前` → `兄弟モジュール.名前`
    （旧ファイルが import していた名前は、新しい側でちょうど 1 つのモジュールが同じ元から import しているときだけ、そこを置き場所として同じに扱う）
  - 関数の中の相対 import の深さ
あわせて、名前がちょうど 1 か所に定義されていること・兄弟の間に値の import が無いこと・兄弟モジュールの名前が関数の中の
局所の名前に隠されていないこと・旧ファイルのコメントの行が残っていることを確かめ、対応表（名前 → 置き場所）を出す。
"""
from __future__ import annotations

import argparse
import ast
import subprocess
import symtable
import sys
from collections import Counter
from pathlib import Path

ENTRANCE_ALIAS_PREFIX = "_{pkg}_"   # 旧ファイルが兄弟を引くときの別名（`_es_base` など）


def _top_names(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return [y.id for t in targets for y in (t.elts if isinstance(t, ast.Tuple) else [t]) if isinstance(y, ast.Name)]
    return []


def _definitions(tree: ast.Module) -> dict[str, ast.stmt]:
    """最上位で束縛される名前 → その文（import は除く）。"""
    out: dict[str, ast.stmt] = {}
    for node in tree.body:
        for name in _top_names(node):
            out[name] = node
    return out


def _from_imports(tree: ast.Module, file: str) -> dict[str, str]:
    """最上位の `from X import 名前` で束縛される名前 → 元（絶対のモジュール名.名前）。"""
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            source = _abs_module(file, node.level, node.module) if node.level else (node.module or "")
            for alias in node.names:
                out[alias.asname or alias.name] = f"{source}.{alias.name}"
    return out


def _imported_owners(old_source: str, old_rel: str, files: dict[str, str]) -> dict[str, str]:
    """旧ファイルが import していた名前のうち、新しい側でちょうど 1 つのモジュールが同じ元から import しているもの → そのモジュール。"""
    old = _from_imports(ast.parse(old_source), old_rel)
    holders: dict[str, list[str]] = {}
    for file, source in files.items():
        if file == old_rel:
            continue
        for name, origin in _from_imports(ast.parse(source), file).items():
            if old.get(name) == origin:
                holders.setdefault(name, []).append(Path(file).stem)
    return {name: mods[0] for name, mods in holders.items() if len(mods) == 1}


def _abs_module(file: str, level: int, module: str | None) -> str:
    pkg = file[:-3].split("/")[:-1]
    if level > 1:
        pkg = pkg[: -(level - 1)]
    return ".".join(pkg + ([module] if module else []))


class _Normalize(ast.NodeTransformer):
    """比べる前の正規化: `兄弟.名前` を `名前` に戻し、相対 import を絶対名にする。"""

    def __init__(self, file: str, owners: dict[str, str], aliases: dict[str, str]):
        self.file, self.owners, self.aliases = file, owners, aliases

    def visit_Attribute(self, node: ast.Attribute):
        self.generic_visit(node)
        owner = self.aliases.get(node.value.id) if isinstance(node.value, ast.Name) else None
        if owner is not None and owner == self.owners.get(node.attr):
            return ast.copy_location(ast.Name(id=node.attr, ctx=node.ctx), node)
        return node

    def visit_ImportFrom(self, node: ast.ImportFrom):
        if node.level:
            return ast.ImportFrom(module=_abs_module(self.file, node.level, node.module), names=node.names, level=0)
        return node


def _dump(node: ast.stmt, file: str, owners: dict[str, str], aliases: dict[str, str]) -> str:
    return ast.dump(_Normalize(file, owners, aliases).visit(ast.parse(ast.unparse(node))))


def _local_names(table: symtable.SymbolTable) -> set[str]:
    """このスコープと入れ子のスコープで、局所として束縛される名前。"""
    out = {s.get_name() for s in table.get_symbols() if s.is_local() or s.is_parameter() or s.is_free()}
    for child in table.get_children():
        out |= _local_names(child)
    return out


def _shadowed(source: str, file: str, sibling_aliases: set[str]) -> list[str]:
    """関数の中で、兄弟モジュールの名前が局所の名前に隠されている所。"""
    problems = []
    top = symtable.symtable(source, file, "exec")
    for child in top.get_children():
        hit = sorted(_local_names(child) & sibling_aliases)
        if hit:
            problems.append(f"{file}::{child.get_name()}: 兄弟モジュールの名前 {hit} が局所の名前と同じ")
    return problems


def _comment_lines(source: str) -> Counter:
    return Counter(line.strip() for line in source.split("\n") if line.strip().startswith("#"))


def _load_new(new_dir: Path, old_rel: str, pkg: str) -> tuple[dict, dict, dict, list[str]]:
    """新しい側の (名前→(ファイル, 文)), (名前→モジュール), (ファイル→ソース), 問題の一覧。"""
    files = {f.as_posix(): f.read_text(encoding="utf-8") for f in sorted(new_dir.glob("*.py")) if f.name != "__init__.py"}
    if Path(old_rel).is_file():
        files[old_rel] = Path(old_rel).read_text(encoding="utf-8")
    where: dict[str, tuple[str, ast.stmt]] = {}
    owners: dict[str, str] = {}
    problems: list[str] = []
    dumps: dict[str, set[str]] = {}
    for file, source in files.items():
        module = Path(file).stem
        for name, node in _definitions(ast.parse(source)).items():
            if file == old_rel and name in ("_OWNERS",):
                continue
            text = ast.dump(node)
            if name in where and text not in dumps[name]:
                problems.append(f"{name}: {where[name][0]} と {file} の両方に、違う中身で定義されている")
            elif name in where and file != old_rel and where[name][0] != old_rel:
                pass   # 同じ文の重複（ロガーなど）は許す
            where.setdefault(name, (file, node))
            dumps.setdefault(name, set()).add(text)
            if file != old_rel:
                owners.setdefault(name, module)
    return where, owners, files, problems


def check(base: str, old_rel: str, new_rel: str) -> int:
    old_source = subprocess.run(["git", "show", f"{base}:{old_rel}"], capture_output=True, text=True, check=True).stdout
    old_defs = _definitions(ast.parse(old_source))
    pkg = Path(new_rel).name
    where, owners, files, problems = _load_new(Path(new_rel), old_rel, pkg)
    modules = sorted({Path(f).stem for f in files if f != old_rel})
    for name, module in _imported_owners(old_source, old_rel, files).items():
        owners.setdefault(name, module)
    table = []
    for name, old_node in old_defs.items():
        if name not in where:
            problems.append(f"{name}: 新しい側に定義が無い")
            continue
        file, new_node = where[name]
        aliases = {(ENTRANCE_ALIAS_PREFIX.format(pkg=pkg) + m) if file == old_rel else m: m for m in modules}
        same = _dump(old_node, old_rel, {}, {}) == _dump(new_node, file, owners, aliases)
        if not same:
            problems.append(f"{name}: 中身が違う（{old_rel} → {file}）")
        table.append((name, file))
    extra = sorted(set(where) - set(old_defs) - {"_Entrance"})
    if extra:
        problems.append(f"旧ファイルに無かった最上位の名前: {extra}")
    for file, source in files.items():
        is_entrance = file == old_rel
        siblings = {(ENTRANCE_ALIAS_PREFIX.format(pkg=pkg) + m) if is_entrance else m for m in modules}
        problems += _shadowed(source, file, siblings)
        for node in ast.walk(ast.parse(source)):
            if not is_entrance and isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in modules:
                problems.append(f"{file}:{node.lineno}: 兄弟から値を import している（`from . import {node.module}` の形にする）")
    lost = _comment_lines(old_source) - sum((_comment_lines(s) for s in files.values()), Counter())
    if lost:
        problems.append(f"旧ファイルのコメントの行が残っていない: {sorted(lost)[:5]}（計 {sum(lost.values())} 行）")
    print("| 名前 | 置き場所 |\n|---|---|")
    for name, file in table:
        print(f"| `{name}` | `{file}` |")
    print(f"\n名前 {len(old_defs)} 個・置き場所 {len({f for _, f in table})} ファイル・問題 {len(problems)} 件")
    for p in problems:
        print("NG:", p)
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="分ける前のコミット")
    parser.add_argument("--old", required=True, help="分ける前のファイル（リポジトリ相対）")
    parser.add_argument("--new", required=True, help="分けた先のパッケージ（リポジトリ相対）")
    args = parser.parse_args(argv)
    return check(args.base, args.old, args.new)


if __name__ == "__main__":
    sys.exit(main())
