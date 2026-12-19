"""ファイルの参照の逆引き（`scripts/ci/gate_slice.py` が使う）。git は叩かない。

「このファイルを使っているのは誰か」を、import・パスやモジュール名を指す文字列・フォルダの走査から求める。
見つからないことは「影響が無い」ことを意味しない。呼び出し側は、試験が 1 つも見つからないファイルを全件へ昇格させる。
"""
from __future__ import annotations

import ast
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

# 参照元として読む置き場。文書（.md）・期待値・架空の資料は、ほかのファイルを使う側にならないので読まない。
_SOURCE_DIRS = ("sherpa", "scripts", "tests", "web", "docker", "deploy", "eval", "tools", ".github", ".claude/skills")
_SKIP_DIRS = {"__pycache__", "node_modules", "vendor", "goldens", "fixtures", ".venv", "data", "tmp", "dist", "build", ".git",
              "venv", ".venv-ocr", ".venv-mcp", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
# 取ってきた外部のプログラム・他人のソースの置き場（git の対象外）。
_SKIP_PATHS = {"tools/codex", "tools/ms-playwright", "tools/marp", "eval/terasoluna/src"}
_TEXT_SUFFIXES = {".sh", ".js", ".html", ".css", ".yml", ".yaml", ".toml", ".service", ".plist", ".conf", ".env", ""}
_MAX_BYTES = 2_000_000
_TOKEN_RE = re.compile(r"[\w.\-/]+")
_DOTTED_RE = re.compile(r"\b(?:sherpa|scripts|tests)(?:\.\w+)+")
_ROUTE_CALLS = {"get", "post", "put", "delete", "patch", "api_route", "websocket"}
_ROOT_NAMES = {"ROOT", "REPO", "REPO_ROOT"}
_RE_FILE_OR_SUITE = re.compile(r"\.[^/]*$|/[A-Z][A-Za-z]*file$|^[A-Z][A-Za-z]*file$|^tests(/[^/]+)?$")   # スイートの置き場は sys.path 用の名指し


@dataclass(frozen=True)
class _Scan:
    """フォルダの走査 1 つ。`suffix` は走査の glob の拡張子（空なら何でも）。"""
    folder: str
    recursive: bool
    suffix: str = ""

    def covers(self, file: str) -> bool:
        head = file.rpartition("/")[0]
        inside = head == self.folder or (self.recursive and (not self.folder or head.startswith(self.folder + "/")))
        return inside and (not self.suffix or file.endswith(self.suffix))


@dataclass
class _Source:
    """参照元 1 ファイルが指しているもの。"""
    imports: set[str] = field(default_factory=set)      # 絶対のモジュール名（`from a import b` は a と a.b）
    taken: dict[str, set[str]] = field(default_factory=dict)    # `from a import b` の a → b の集まり
    names: set[str] = field(default_factory=set)        # `x.名前` の形で使っている名前
    params: set[str] = field(default_factory=set)       # 関数の引数の名前（試験が fixture を受け取る形）
    tokens: set[str] = field(default_factory=set)       # 文字列の中のパスらしい語
    dotted: set[str] = field(default_factory=set)       # 文字列の中のモジュール名らしい語
    routes: set[tuple[str, ...]] = field(default_factory=set)   # router が受ける URL の、変数の前までの段
    prefix: tuple[str, ...] = ()                                # `APIRouter(prefix=…)` の段
    urls: set[tuple[str, ...]] = field(default_factory=set)     # `/` で始まる文字列の段（変数の前まで）
    scans: set[_Scan] = field(default_factory=set)
    folders: set[str] = field(default_factory=set)      # 名指ししているフォルダ・ファイル（木の根からの相対）
    loads_by_stem: bool = False                         # 拡張子なしの名前から読む（`f"{name}.py"`・`import_module(name)`）か


class _PyReader(ast.NodeVisitor):
    """Python 1 ファイルの参照を集める。パスの式は、根が分かるものだけ木の根からの相対パスへ解決する。"""

    def __init__(self, rel: str):
        self.rel = rel
        self.src = _Source()
        self._env: dict[str, set[str]] = {}
        self._aliases: dict[str, str] = {}
        self._doc: set[int] = set()
        self._unresolved_scan = False

    def read(self, tree: ast.Module) -> _Source:
        nodes = list(ast.walk(tree))
        for node in nodes:
            self._collect_names(node)
        for node in nodes:      # 変数の中身は後ろの行の式から使われるので、先に全部ためる
            self._collect_env(node)
        inner = {id(n.left) for n in nodes if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)}
        for node in nodes:
            self._collect_refs(node, inner)
        if self._unresolved_scan:   # 引数で受けたフォルダを走査する形。名指ししているフォルダを走査するとみなす
            self.src.scans |= {_Scan(f, True) for f in self.src.folders if f and not _RE_FILE_OR_SUITE.search(f)}
        return self.src

    def _collect_names(self, node: ast.AST) -> None:
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                self._doc.add(id(first.value))
        if isinstance(node, ast.Import):
            for a in node.names:
                self.src.imports.add(a.name)
                self._aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                package = self.rel[: -len(".py")].split("/")[:-1]
                up = package[: len(package) - (node.level - 1)]
                base = ".".join([*up, base] if base else up)
            self.src.imports.add(base)
            self.src.taken.setdefault(base, set()).update(n for a in node.names for n in (a.name, a.asname) if n)
            for a in node.names:
                self.src.imports.add(f"{base}.{a.name}")
                self._aliases[a.asname or a.name] = f"{base}.{a.name}"

    def _collect_env(self, node: ast.AST) -> None:
        if isinstance(node, ast.Assign):
            pairs = [(t, node.value) for t in node.targets]
        elif isinstance(node, (ast.For, ast.comprehension)):
            items = node.iter.elts if isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)) else []
            pairs = [(node.target, item) for item in items]
        else:
            return
        for target, value in pairs:
            for name, source in _paired(target, value):      # `名前 = 取ってきたモジュール.名前` で出し直す形
                module = self._aliases.get(source.value.id) if isinstance(source, ast.Attribute) and isinstance(source.value, ast.Name) else None
                if module:
                    self.src.taken.setdefault(module, set()).add(name)
            if isinstance(target, ast.Name):
                self._env.setdefault(target.id, set()).update(self._resolve(value))

    def _resolve(self, node: ast.AST) -> set[str]:
        """パスの式が指しうる場所（木の根からの相対・根は空文字）。分からなければ空集合。"""
        if isinstance(node, ast.Name):
            return self._env.get(node.id) or ({""} if node.id.lstrip("_") in _ROOT_NAMES else set())
        if isinstance(node, ast.Attribute):
            if node.attr == "__file__" and isinstance(node.value, ast.Name):
                mod = self._aliases.get(node.value.id, "")
                return {mod.replace(".", "/") + "/__init__.py"} if mod else set()
            if node.attr == "parent":
                return {p.rpartition("/")[0] for p in self._resolve(node.value)}
            return {""} if node.attr.lstrip("_") in _ROOT_NAMES else set()
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
                up = node.slice.value + 1
                return {"/".join(p.split("/")[:-up]) for p in self._resolve(node.value.value)}
            return set()
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in {"Path", "str", "sorted", "fspath"} and node.args:
                arg = node.args[0]
                return {self.rel} if isinstance(arg, ast.Name) and arg.id == "__file__" else self._resolve(arg)
            if name in {"resolve", "absolute"} and isinstance(node.func, ast.Attribute):
                return self._resolve(node.func.value)
            return set()
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
                tail = node.right.value.strip("/")
                return {f"{p}/{tail}".strip("/") for p in self._resolve(node.left)}
        return set()

    def _collect_refs(self, node: ast.AST, inner: set[int]) -> None:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in inner:
            self.src.folders |= self._resolve(node) or self._resolve(node.left)
            if isinstance(node.right, ast.JoinedStr) and node.right.values:
                last = node.right.values[-1]
                self.src.loads_by_stem |= isinstance(last, ast.Constant) and str(last.value).endswith(".py")
        elif isinstance(node, ast.Attribute):
            self.src.names.add(node.attr)
        elif isinstance(node, ast.arg):
            self.src.params.add(node.arg)
        elif isinstance(node, ast.Call):
            self._collect_scan(node)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in self._doc:
            self.src.tokens.update(t.strip("/") for t in _TOKEN_RE.findall(node.value))
            self.src.dotted.update(_DOTTED_RE.findall(node.value))
            if node.value.startswith("/"):
                self.src.urls.add(_url_head(node.value))
            if "ls-files" in node.value:
                self.src.scans.add(_Scan("", True))

    def _collect_scan(self, node: ast.Call) -> None:
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        first = node.args[0] if node.args else None
        if name == "APIRouter":
            for kw in node.keywords:
                if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                    self.src.prefix = _url_head(str(kw.value.value))
        if name in _ROUTE_CALLS and isinstance(first, ast.Constant) and str(first.value).startswith("/"):
            self.src.routes.add(_url_head(first.value))
        if name == "import_module" and not isinstance(first, ast.Constant):
            self.src.loads_by_stem = True
        if name in {"walk", "listdir", "scandir"} and first is not None:
            places, pattern, recursive = self._resolve(first), "", name == "walk"
        elif name in {"rglob", "glob", "iterdir"} and isinstance(func, ast.Attribute):
            places, recursive = self._resolve(func.value), name == "rglob"
            pattern = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ""
        else:
            return
        if not places:
            self._unresolved_scan = True
            return
        lead, _, leaf = pattern.rpartition("/")
        recursive = recursive or "*" in lead
        lead = lead.split("*")[0].strip("/")
        suffix = os.path.splitext(leaf)[1]
        suffix = "" if "*" in suffix else suffix
        self.src.scans |= {_Scan(f"{p}/{lead}".strip("/"), recursive, suffix) for p in places}


def _url_head(url: str) -> tuple[str, ...]:
    return tuple(_segments(re.split(r"[{?#]", url)[0]))


def _read_text(text: str) -> _Source:
    src = _Source()
    body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    src.tokens.update(t.strip("/") for t in _TOKEN_RE.findall(body))
    src.dotted.update(_DOTTED_RE.findall(body))
    return src


def _paired(target: ast.AST, value: ast.AST) -> list[tuple[str, ast.AST]]:
    """代入の左の名前と右の式の組。`a, b = x.a, x.b` は 2 組に分ける。左右の形が合わなければ空。"""
    if isinstance(target, ast.Name):
        return [(target.id, value)]
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
        return [pair for t, v in zip(target.elts, value.elts, strict=True) for pair in _paired(t, v)]
    return []


def only_re_exports(path: Path) -> bool:
    """モジュールが、説明・import・`__all__`・ほかのモジュールの名前の出し直しだけか。
    呼び出し・分岐・定義・登録を 1 つでも持つもの、読めないもの、形が分からないものは False。"""
    try:
        body = ast.parse(path.read_text(encoding="utf-8")).body
    except (OSError, SyntaxError):
        return False

    def plain(node: ast.stmt) -> bool:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return True
        if isinstance(node, ast.Expr):
            return isinstance(node.value, ast.Constant)
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            return False
        if ast.unparse(node.targets[0]) == "__all__":
            return not any(isinstance(n, ast.Call) for n in ast.walk(node.value))
        pairs = _paired(node.targets[0], node.value)
        return bool(pairs) and all(isinstance(v, (ast.Name, ast.Attribute)) for _, v in pairs)
    return all(plain(n) for n in body)


def _is_named_fixture(node: ast.stmt) -> bool:
    """試験が名前で呼んだときだけ動く fixture か（`autouse` のもの・別名を付けたものは含まない）。"""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or len(node.decorator_list) != 1:
        return False
    mark = node.decorator_list[0]
    call = mark if isinstance(mark, ast.Call) else None
    if ast.unparse(call.func if call else mark) not in ("pytest.fixture", "fixture"):
        return False
    return call is None or (not call.args and {k.arg for k in call.keywords} <= {"scope", "params", "ids"})


def changed_fixtures(before: str, path: Path) -> set[str] | None:
    """conftest.py の違いが、名前で呼ばれる fixture だけなら、その名前（それを受け取る fixture を含む）。ほかも違えば None。"""
    def split(text: str) -> tuple[dict[str, ast.stmt], list[str]]:
        named, rest = {}, []
        for node in ast.parse(text).body:
            if _is_named_fixture(node):
                named[node.name] = node
            else:
                rest.append(ast.dump(node))
        return named, rest

    try:
        after = path.read_text(encoding="utf-8")
        (old, old_rest), (new, new_rest) = split(before), split(after)
    except (OSError, SyntaxError):
        return None
    if old_rest != new_rest:
        return None
    names = {n for n in {*old, *new} if n not in old or n not in new or ast.dump(old[n]) != ast.dump(new[n])}
    takes = {n.name: {a.arg for a in [*n.args.posonlyargs, *n.args.args, *n.args.kwonlyargs]}
             for n in ast.parse(after).body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    while True:
        more = {n for n, args in takes.items() if args & names} - names
        if not more:
            return names
        if more - set(new):     # autouse の fixture やフックが受け取っているなら、全部の試験に効く
            return None
        names |= more


def has_slow_tests(path: Path) -> bool:
    """印 slow（`pytest.mark.slow`）を本当に付けているか。文字列の中に書いてあるだけのものは数えない。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if "mark.slow" not in text:
        return False
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return True
    return any(isinstance(n, ast.Attribute) and n.attr == "slow" and isinstance(n.value, ast.Attribute) and n.value.attr == "mark"
               for n in ast.walk(tree))


def _segments(path: str) -> list[str]:
    return [p for p in path.split("/") if p not in ("", ".", "..")]


def _may_point_to(token: str, file: str) -> bool:
    """文字列の語 `token` が `file` を指しうるか（後ろから比べ、短い方の段数だけ一致すればよい）。"""
    a, b = _segments(token), file.split("/")
    n = min(len(a), len(b))
    return n > 0 and a[-n:] == b[-n:]


class RefIndex:
    """リポジトリの木を 1 回だけ読み、参照の逆引きに答える。"""

    def __init__(self, repo_root: Path):
        self.root = Path(repo_root)
        self.sources: dict[str, _Source] = {}
        self.syntax_errors: list[str] = []
        self._names: Counter[str] = Counter()               # 木の全体での、同じ名前のファイルの数
        self._load()
        self._by_import: dict[str, set[str]] = defaultdict(set)
        self._by_dotted: dict[str, set[str]] = defaultdict(set)
        self._by_name: dict[str, set[tuple[str, str]]] = defaultdict(set)
        self._scans = [(rel, scan) for rel, src in self.sources.items() for scan in src.scans]
        for rel, src in self.sources.items():
            for mod in src.imports:
                self._by_import[mod].add(rel)
            for dotted in src.dotted:
                parts = dotted.split(".")
                for i in range(2, len(parts) + 1):
                    self._by_dotted[".".join(parts[:i])].add(rel)
            for tok in src.tokens | src.folders:
                self._by_name[tok.rsplit("/", 1)[-1]].add((rel, tok))

    def _load(self) -> None:
        for _dir, dirs, files in os.walk(self.root):
            dirs[:] = self._readable(_dir, dirs, _SKIP_DIRS - {"fixtures", "goldens"})
            self._names.update(files)
        if self.root.is_dir():
            for path in sorted(p for p in self.root.iterdir() if p.is_file()):
                self._read(path)
        for name in _SOURCE_DIRS:
            for dirpath, dirs, files in os.walk(self.root / name):
                dirs[:] = sorted(self._readable(dirpath, dirs, _SKIP_DIRS))
                for f in sorted(files):
                    self._read(Path(dirpath) / f)

    def _readable(self, parent: str, dirs: list[str], skip: set[str]) -> list[str]:
        def wanted(d: str) -> bool:
            path = os.path.join(parent, d)      # 中に `.git` があるのは、別の作業場所や別のリポジトリ
            return (d not in skip and os.path.relpath(path, self.root) not in _SKIP_PATHS
                    and not os.path.exists(os.path.join(path, ".git")))
        return [d for d in dirs if wanted(d)]

    def _read(self, path: Path) -> None:
        rel = path.relative_to(self.root).as_posix()
        if path.suffix != ".py" and path.suffix not in _TEXT_SUFFIXES:
            return
        try:
            if path.stat().st_size > _MAX_BYTES:
                return
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return
        if path.suffix != ".py":
            self.sources[rel] = _read_text(text)
            return
        try:
            self.sources[rel] = _PyReader(rel).read(ast.parse(text))
        except SyntaxError:
            self.syntax_errors.append(rel)

    def users_of(self, file: str) -> set[str]:
        """`file` を使っているファイル（自分は除く）。名前を出し直す入口（`sherpa.store` など）を通した利用を含む。"""
        out = self._direct_users(file)
        if file.startswith("sherpa/") and file.endswith(".py"):
            out |= self._users_through_entrances(file, out)
        out.discard(file)
        return out

    def _users_through_entrances(self, file: str, direct: set[str]) -> set[str]:
        """`file` から取った名前を、その取った側のモジュール（入口）の名前として使っているファイル。"""
        module = file[: -len(".py")].replace("/", ".").removesuffix(".__init__")
        out: set[str] = set()
        for entrance in direct:
            names = self.sources[entrance].taken.get(module, set()) if entrance.startswith("sherpa/") else set()
            if names:
                door = entrance[: -len(".py")].replace("/", ".").removesuffix(".__init__")
                for user in self._by_import.get(door, set()) | self._by_dotted.get(door, set()):
                    src = self.sources[user]
                    if names & (src.names | src.tokens | src.taken.get(door, set())):
                        out.add(user)
        return out

    def _direct_users(self, file: str) -> set[str]:
        out: set[str] = set()
        name = file.rsplit("/", 1)[-1]
        if name == "__init__.py":
            out |= self._users_of_package(file.rpartition("/")[0].replace("/", "."))
        elif file.endswith(".py"):
            dotted, stem = file[: -len(".py")].replace("/", "."), name[: -len(".py")]
            out |= self._by_import.get(dotted, set()) | self._by_dotted.get(dotted, set())
            out |= self._by_import.get(dotted.rpartition(".")[0] + ".*", set())
            if not file.startswith("sherpa/") and stem not in sys.stdlib_module_names:
                out |= self._by_import.get(stem, set())     # 置き場を sys.path に足して名前だけで import する形
                out |= {rel for rel, tok in self._by_name.get(stem, ()) if tok == stem and self.sources[rel].loads_by_stem}
        if name != "__init__.py":
            # ありふれた名前（README.md など）だけの語は、どのファイルのことか分からないので数えない。
            least = 2 if self._names[name] > 1 else 1
            out |= {rel for rel, tok in self._by_name.get(name, ()) if len(_segments(tok)) >= least and _may_point_to(tok, file)}
        return out

    def _users_of_package(self, package: str) -> set[str]:
        """パッケージの `__init__.py` は、その中のどのモジュールを読むときにも動く。"""
        out: set[str] = set()
        for index in (self._by_import, self._by_dotted):
            for mod, users in index.items():
                if mod == package or mod.startswith(package + "."):
                    out |= users
        return out

    def is_door(self, file: str) -> bool:
        """`file`（`__init__.py`）が、名前を出し直すだけの入口か。同じパッケージの、登録をするモジュール（URL を受ける・登録簿・
        名前からモジュールを探して読む）を読み込むものは、読み込むこと自体が登録になるので含めない。"""
        src = self.sources.get(file)
        if src is None or not only_re_exports(self.root / file):
            return False
        package = file.rpartition("/")[0]
        parts = {m.replace(".", "/") for m in src.imports if m.replace(".", "/").startswith(package + "/")}
        found = {p: self.sources[f"{p}.py"] for p in parts if f"{p}.py" in self.sources}
        return not any(s.routes or s.loads_by_stem or "registry" in p.rpartition("/")[2] for p, s in found.items())

    def files_naming(self, names: set[str]) -> set[str]:
        """`names` を関数の引数か文字列（`usefixtures` など）に書いているファイル。"""
        return {rel for rel, src in self.sources.items() if names & (src.params | src.tokens)}

    def callers_of_routes(self, file: str) -> set[str]:
        """`file`（router）が受ける URL を呼んでいるファイル。接頭辞は、router を取ってきた先のものも付ける。"""
        own = self.sources.get(file)
        if own is None:
            return set()
        prefixes = {()} | {own.prefix}
        for module in own.taken:
            for place in (module.replace(".", "/") + ".py", module.replace(".", "/") + "/__init__.py"):
                if place in self.sources:
                    prefixes.add(self.sources[place].prefix)
        routes = {p + r for p in prefixes for r in own.routes if r}
        return {rel for rel, src in self.sources.items()
                if rel != file and any(u[:len(r)] == r for r in routes for u in src.urls)}

    def scanners_of(self, file: str, *, whole_tree: bool = True) -> set[str]:
        """`file` の置き場を走査しているファイル。`whole_tree=False` なら、木の全体を走査するだけのものを除く。"""
        return {rel for rel, scan in self._scans if rel != file and (whole_tree or scan.folder) and scan.covers(file)}

    def folder_users_of(self, file: str) -> set[str]:
        """`file` を含むフォルダのうち、いちばん近い（2 段以上の）ものを名指ししているファイル（資料や期待値の束のため）。"""
        parts = file.split("/")[:-1]
        for i in range(len(parts), 1, -1):
            folder = "/".join(parts[:i])
            users = {rel for rel, tok in self._by_name.get(parts[i - 1], ())
                     if len(_segments(tok)) >= 2 and _may_point_to(tok, folder)}
            if users:
                return users - {file}
        return set()
