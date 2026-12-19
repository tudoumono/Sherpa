#!/usr/bin/env python3
"""旧の入口の付け替えが「名前の読み替えだけ」になっているかを確かめる（読み取りだけ）。

  python scripts/refactor/shim_check.py --base <ref> --entrance sherpa.api

基点（`--base`）と今の作業ツリーで変わった .py を、AST で比べる。許す違いは次の 2 つだけ。
  - 入口の名前の読み替え: `入口.名前`・`from 入口 import 名前` → 置き場所のモジュールの名前（入口の表は基点の入口のファイルから読む）。
    差し替えの対象（`monkeypatch.setattr(入口, "名前")`・`mock.patch("入口.名前")`）も同じに扱う。
  - import の文の形（置き場所のモジュールの import が増え、入口の import が減るだけ）。
それ以外の違い（中身の変更・データの値の書き換え・関係の無い import の増減・ファイルの追加と削除）を一覧に出して失敗する。
"""
from __future__ import annotations

import argparse
import ast
import difflib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.refactor import shim_rewrite as sr  # noqa: E402

_DOTTED = re.compile(r"[A-Za-z_][\w]*(\.[A-Za-z_]\w*)+")
_MARK = "§"


def canon(dotted: str, tables: list[sr.Table]) -> str:
    """入口を通る名前を、表の置き場所の名前に直す（入れ子の入口も辿る）。"""
    for _ in range(8):
        before = dotted
        for t in tables:
            if not dotted.startswith(t.entrance + "."):
                continue
            head, _, tail = dotted[len(t.entrance) + 1:].partition(".")
            if head in t.owners:
                module, attr = t.owners[head]
                dotted = f"{module}.{attr}" + (f".{tail}" if tail else "")
            elif head in t.modules:
                dotted = t.modules[head] + (f".{tail}" if tail else "")
        if dotted == before:
            return dotted
    return dotted


class _Canon(ast.NodeTransformer):
    """比べる前の正規化: モジュールや取り込んだ名前を通る読みを、表で直した完全な名前 1 つにし、import の文を外す。
    文字列は差し替えの対象（`mock.patch("入口.名前")` などの最初の引数）だけを読み替える（データの値はそのまま比べる）。"""

    def __init__(self, root: Path, rel: str, tree: ast.AST, tables: list[sr.Table]):
        self.tables = tables
        self.modules = sr._module_aliases(root, rel, tree)
        self.names: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base = sr._abs_from(rel, node)
                for a in node.names:
                    if (a.asname or a.name) not in self.modules and a.name != "*":
                        self.names[a.asname or a.name] = f"{base}.{a.name}"

    def _dotted(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self.modules.get(node.id) or self.names.get(node.id)
        if isinstance(node, ast.Attribute):
            head = self._dotted(node.value)
            return f"{head}.{node.attr}" if head else None
        return None

    def _name(self, dotted: str, ctx) -> ast.Name:
        return ast.Name(id=_MARK + canon(dotted, self.tables), ctx=ctx)

    def visit_Import(self, node):
        return None

    def visit_ImportFrom(self, node):
        return None

    def visit_Attribute(self, node):
        dotted = self._dotted(node)
        return self._name(dotted, node.ctx) if dotted else self.generic_visit(node)

    def visit_Name(self, node):
        dotted = self._dotted(node)
        return self._name(dotted, node.ctx) if dotted else node

    def visit_Call(self, node):
        func = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        first = node.args[0] if node.args else None
        if (func in sr._STRING_PATCH_CALLS and isinstance(first, ast.Constant) and isinstance(first.value, str)
                and _DOTTED.fullmatch(first.value)):
            node.args[0] = ast.Constant(value=canon(first.value, self.tables))
        hit = sr._patch_target(node)
        if hit and isinstance(hit[0], ast.Name) and hit[0].id in self.modules:
            target = canon(f"{self.modules[hit[0].id]}.{hit[1]}", self.tables)
            node.args[0] = ast.Name(id=_MARK + target.rpartition(".")[0], ctx=ast.Load())
        return self.generic_visit(node)


def _imports(rel: str, tree: ast.AST, tables: list[sr.Table]) -> dict[str, set[str]]:
    """import した名前を、囲む関数・クラスの名前（最上位は空）ごとに集める。"""
    out: dict[str, set[str]] = {}

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, f"{scope}.{child.name}" if scope else child.name)
            elif isinstance(child, ast.Import):
                out.setdefault(scope, set()).update(a.name for a in child.names)
            elif isinstance(child, ast.ImportFrom):
                base = sr._abs_from(rel, child)
                out.setdefault(scope, set()).update(canon(f"{base}.{a.name}", tables) for a in child.names)
            else:
                visit(child, scope)
    visit(tree, "")
    return out


def _related(imported: set[str], tables: list[sr.Table]) -> set[str]:
    """基点の同じ場所の import から付け替えで増えてよい置き場所のモジュール。"""
    out: set[str] = set()
    for t in tables:
        targets = {m for m, _ in t.owners.values()} | set(t.modules.values())
        if t.entrance in imported:
            out |= targets
        out |= {m for m in targets if any(i.startswith(m + ".") for i in imported)}
    return out


def _statements(root: Path, rel: str, source: str, tables: list[sr.Table]) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    canon_tree = _Canon(root, rel, tree, tables).visit(tree)
    return [(s.lineno, ast.dump(s)) for s in canon_tree.body]


def compare_file(root: Path, rel: str, before: str, after: str, tables: list[sr.Table]) -> list[str]:
    """1 つのファイルの基点と今を比べ、読み替え以外の違いを返す。"""
    problems: list[str] = []
    old, new = _statements(root, rel, before, tables), _statements(root, rel, after, tables)
    matcher = difflib.SequenceMatcher(a=[d for _, d in old], b=[d for _, d in new], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        where_old = f"{old[i1][0]}" if i1 < i2 else "-"
        where_new = f"{new[j1][0]}" if j1 < j2 else "-"
        problems.append(f"{rel}: 読み替え以外の違い（基点 {where_old} 行目〜・今 {where_new} 行目〜）")
    entrances = {t.entrance for t in tables}
    targets = {m for t in tables for m, _ in t.owners.values()} | {m for t in tables for m in t.modules.values()}
    old_scopes, new_scopes = _imports(rel, ast.parse(before), tables), _imports(rel, ast.parse(after), tables)
    for scope in sorted(set(old_scopes) | set(new_scopes)):
        old_imports, new_imports = old_scopes.get(scope, set()), new_scopes.get(scope, set())
        where = f"（{scope} の中）" if scope else ""
        related = _related(old_imports, tables)
        gone = {m for m in old_imports - new_imports
                if m not in entrances and not any(m.startswith(f"{a}.") for a in targets)}
        added = {m for m in new_imports - old_imports if m not in related}
        problems += [f"{rel}: import が消えた: {m}{where}" for m in sorted(gone)]
        problems += [f"{rel}: 置き場所以外の import が増えた: {m}{where}" for m in sorted(added)]
    return problems


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), "-c", "core.quotePath=false", *args],
                          check=True, capture_output=True, text=True).stdout


def _base_rel(root: Path, base: str, entrance: str) -> str:
    rel = entrance.replace(".", "/") + ".py"
    ok = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{base}:{rel}"], capture_output=True).returncode == 0
    return rel if ok else entrance.replace(".", "/") + "/__init__.py"


def check(root: Path, base: str, entrances: list[str], paths=sr.DEFAULT_PATHS) -> tuple[int, list[str]]:
    """基点と今の作業ツリーを比べ、(比べたファイルの数, 問題の一覧) を返す。"""
    tables, entrance_files = [], set()
    for e in entrances:
        rel = _base_rel(root, base, e)
        entrance_files.add(rel)
        tables.append(sr.build_table(root, e, _git(root, "show", f"{base}:{rel}"), rel=rel))
    scope = tuple(f"{p}/" for p in paths)
    problems: list[str] = []
    compared = 0
    changes = [line.split("\t") for line in _git(root, "diff", "--name-status", base).splitlines() if line]
    changes += [["A", rel] for rel in _git(root, "ls-files", "--others", "--exclude-standard").splitlines()]
    for status, *names in changes:
        rel = names[-1]
        if not rel.endswith(".py") or not rel.startswith(scope):
            continue
        if status == "D" and rel in entrance_files:
            continue
        if status != "M":
            problems.append(f"{rel}: 変更の種類 {status}（読み替えだけの付け替えでは、ファイルの追加・削除・改名をしない）")
            continue
        compared += 1
        problems += compare_file(root, rel, _git(root, "show", f"{base}:{rel}"),
                                 (root / rel).read_text(encoding="utf-8"), tables)
    return compared, problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True, help="付け替えの前のコミット")
    ap.add_argument("--entrance", action="append", required=True, help="付け替えた入口（モジュール名・複数可）")
    ap.add_argument("--root", default=str(ROOT), help="リポジトリのルート")
    ap.add_argument("--paths", nargs="*", default=list(sr.DEFAULT_PATHS), help="比べる場所（ルートからの相対）")
    args = ap.parse_args(argv)
    compared, problems = check(Path(args.root), args.base, args.entrance, args.paths)
    for p in problems:
        print(f"NG: {p}")
    print(f"比べたファイル {compared} 件・問題 {len(problems)} 件")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
