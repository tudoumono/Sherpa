"""変更したファイルについて、分割の目安と基点からの行数増加を検査する。"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.PIPE).stdout


def _changed(root: Path, ref: str, exact: bool):
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    base = commit if exact else _git(root, "merge-base", commit, "HEAD").decode().strip()
    entries = iter(_git(root, "diff", "--find-renames", "--name-status", "-z", base, "--").split(b"\0"))
    changed = {}
    for status in entries:
        if status:
            source = os.fsdecode(next(entries))
            target = os.fsdecode(next(entries)) if status.startswith(b"R") else source
            changed[target] = None if status == b"A" else source
    for path in _git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        if path:
            changed[os.fsdecode(path)] = None
    return base, changed


def _js_functions(data: bytes):
    from tree_sitter import Language, Parser
    import tree_sitter_javascript

    parser = Parser(Language(tree_sitter_javascript.language()))
    tree = parser.parse(data)
    if tree.root_node.has_error:
        raise ValueError("JavaScript の構文を解析できません")
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(reversed(node.named_children))
        if node.type not in {"function_declaration", "function_expression", "arrow_function",
                             "generator_function", "generator_function_declaration", "method_definition"}:
            continue
        name = node.child_by_field_name("name")
        if not name and node.parent.type in {"variable_declarator", "assignment_expression", "pair"}:
            name = node.parent.named_children[0]
        label = name.text.decode() if name else "無名関数"
        yield label, node.end_point[0] - node.start_point[0] + 1, node.start_point[0] + 1


def _functions(path, data):
    if path.endswith(".py"):
        for node in ast.walk(ast.parse(data)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield node.name, node.end_lineno - node.lineno + 1, node.lineno
    elif path.endswith((".js", ".mjs")):
        yield from _js_functions(data)


def check(root, ref, files, count_lines, *, exact=False):
    """基点から増えた分だけを止める。縮小中の既存ファイルには分割の目安を示す。"""
    base, changed = _changed(root, ref, exact)
    failures = []
    for rel, path in files:
        if rel not in changed or path.is_symlink():
            continue
        source = changed[rel]
        old = _git(root, "show", f"{base}:{source}") if source else b""
        data = path.read_bytes()
        before, after = count_lines(old), count_lines(data)
        if after > 700 and after > before:
            failures.append(f"{rel}: {before} → {after} 行。700 行を超えて増えるため、先に責務を分けてください")
        elif after > 500:
            print(f"注意 {rel}: {before} → {after} 行。分割できる責務を確認してください")
        threshold = 50 if rel.endswith(".py") else 100
        if after <= threshold:
            continue
        try:
            for name, size, line in _functions(rel, data):
                if size > threshold:
                    print(f"注意 {rel}:{line} {name} は {size} 行。関数の分割を検討してください")
        except (SyntaxError, ValueError) as exc:
            failures.append(f"{rel}: 関数の長さを確認できません（{exc}）")
    return failures
