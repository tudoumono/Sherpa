"""読み取りの道具（`sherpa/parts/read/kb_tools/`）の出力を固定する補助（部品へ分ける・`run_tool` を割る前後で出力が変わらないことの網）。

試験（test_read_tools_golden.py）と期待値の作り直し・比べ（scripts/golden/read_tools_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- ケース（`_read_tools_golden_cases*`）: 一時の資料フォルダと派生領域に架空の資料を置き、道具（`run_tool`）とモジュールの関数を順に呼ぶ。
- 差し替えるのは外部境界だけ: ES の HTTP（`urllib.request.urlopen`）・埋め込みの HTTP（`sherpa.llm` の opener）・Neo4j のドライバ
  （`neo4j.GraphDatabase.driver`）・Postgres（`sherpa.store` の読み取りと `psycopg.connect`）・時計（`time.monotonic`・`time.sleep`）。
  rg は本物を走らせて引数を記録する。外部境界では通らない失敗の分岐だけ、`faults` で依存先の関数を失敗させる。
- 持つ値: 呼び出しごとの戻り値の全体（鍵の並びも見る）・例外・控えた点数と順位・外部境界への問い合わせの順と中身・`sherpa` のログ。
"""
from __future__ import annotations

import atexit
import difflib
import gc
import hashlib
import importlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import warnings
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "read_tools"
WORLD = "rt-golden"
ES_BASE = "http://es-fake.test:9200"
OLLAMA_BASE = "http://ollama-fake.test:11434"
EMBED_DIM = 4
CLOCK_START = 1000.0
PAST = 1.0          # 時計（CLOCK_START）より前の期限
FUTURE = 1.0e8      # 時計より後の期限
_MTIME = 1_600_000_000

# 守ること: ケースの中ではこの接頭辞の環境変数を全部外し、ケースが決めた値だけを置く。
_ENV_PREFIXES = ("SHERPA_", "OPENAI_", "AZURE_", "OLLAMA_", "CODEX_", "ES_", "NEO4J_", "PG", "DATABASE_URL",
                 "GEMINI_", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_CASE_MODULES = ("_read_tools_golden_cases", "_read_tools_golden_cases_read", "_read_tools_golden_cases_fn",
                 "_read_tools_golden_cases_parts", "_read_tools_golden_cases_grep", "_read_tools_golden_cases_guides")


class _KbTools:
    """読み取りの道具の名前を、それを持つ下位モジュールの今の値で読む（名前の置き場所は 1 つだけ）。"""

    def __getattr__(self, name: str):
        pkg = Path(importlib.import_module("sherpa.parts.read.kb_tools").__file__).parent
        for sub in sorted(p.stem for p in pkg.glob("*.py") if p.stem != "__init__"):
            module = importlib.import_module(f"sherpa.parts.read.kb_tools.{sub}")
            if name in vars(module):
                return vars(module)[name]
        raise AttributeError(name)


def tools():
    return _KbTools()


def all_cases() -> list[str]:
    names: list[str] = []
    for mod in _CASE_MODULES:
        names += list(importlib.import_module(mod).CASES)
    return names


def _spec(name: str) -> dict:
    for mod in _CASE_MODULES:
        cases = importlib.import_module(mod).CASES
        if name in cases:
            return cases[name]
    raise KeyError(name)


class _Norm:
    """記録できる形へ（一時フォルダの絶対パスを印に・集合は並べ替え・鍵の並びは保つ）。"""

    def __init__(self, base: Path):
        from sherpa.ingest import world_neo4j
        self.subs = [(str(base), "<BASE>"), (str(ROOT), "<REPO>"), (sys.executable, "<PYTHON>"),
                     (world_neo4j.GRAPH_SCHEMA_ERA, "<ERA>")]

    def text(self, s: str) -> str:
        for old, new in self.subs:
            s = s.replace(old, new)
        return s

    def __call__(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Path):
            return "path:" + self.text(str(value))
        if isinstance(value, os.stat_result):
            return "<stat>"
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        if isinstance(value, (set, frozenset)):
            return sorted((self(v) for v in value), key=lambda v: json.dumps(v, ensure_ascii=False))
        if isinstance(value, dict):
            return {str(k): self(v) for k, v in value.items()}
        if isinstance(value, bytes):
            return f"bytes:{len(value)}:{hashlib.sha1(value).hexdigest()[:12]}"
        if isinstance(value, io.IOBase):
            data = value.read()
            value.close()
            return f"<file {self(data)}>"
        if value is None or isinstance(value, (int, float, bool)):
            return value
        if hasattr(value, "__dict__") and type(value).__name__ in ("Coverage",):
            return {"<" + type(value).__name__ + ">": self(vars(value))}
        return f"<{type(value).__name__}>"


class _Patches:
    """属性の差し替えと戻し。戻すときは読んだ値を書き戻す。"""

    def __init__(self):
        self._undo: list[Callable[[], None]] = []

    def set(self, obj: Any, name: str, value: Any) -> None:
        old = getattr(obj, name)
        setattr(obj, name, value)
        self._undo.append(lambda: setattr(obj, name, old))

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


class _Clock:
    """`time.monotonic` の偽物。`jump_after` 回より後の呼び出しは `late` を返す（読み取りの途中で期限を過ぎる形）。"""

    def __init__(self, spec: dict):
        self.jump_after = spec.get("jump_after")
        self.late = float(spec.get("late", 1.0e9))
        self.calls = 0

    def monotonic(self) -> float:
        self.calls += 1
        if self.jump_after is not None and self.calls > self.jump_after:
            return self.late
        return CLOCK_START


class _Resp:
    def __init__(self, data: Any):
        self._raw = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")

    def read(self, *a):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(kind: str) -> BaseException:
    if kind.startswith("http:"):
        return urllib.error.HTTPError(ES_BASE, int(kind[5:]), "error", {}, None)
    if kind == "timeout":
        return TimeoutError("timed out")
    return urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))


def _es_hit(h) -> dict:
    """ケースのヒット `[id, score, source, highlight?]` を ES の応答の形にする。"""
    out = {"_id": h[0], "_score": h[1], "_source": h[2]}
    if len(h) > 3 and h[3]:
        out["highlight"] = h[3]
    return out


class FakeEs:
    """偽の ES。`es` の指定（`down`・`meta`・`bm25`・`knn`・`exact`・`parent`・`kw`・`fail`）から応答を返し、要求を記録する。"""

    def __init__(self, world: "World", spec: dict | None):
        self.w, self.spec = world, spec

    def urlopen(self, req, timeout=None):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if not url.startswith(ES_BASE):
            self.w.log("stray", url)
            raise urllib.error.URLError("stray request blocked")
        method = req.get_method()
        path = url[len(ES_BASE):]
        body = json.loads(req.data) if req.data else None
        kind = self._kind(method, path, body)
        self.w.log("es", method, re.sub(r"sherpa-kb-[^/]+", "<IDX>", path), kind, body)
        spec = self.spec
        if spec is None or spec.get("down"):
            raise http_error("refused")
        fail = (spec.get("fail") or {}).get(kind)
        if fail:
            raise http_error(fail)
        if kind == "ping":
            return _Resp({})
        if kind == "alias":
            return _Resp({"<physical>": {"aliases": {}}} if spec.get("alias_many") else {})
        if kind == "mapping":
            if spec.get("meta") is None:
                raise http_error("http:404")
            meta = embed_meta() if spec["meta"] == "embed" else spec["meta"]
            return _Resp({"idx": {"mappings": {"_meta": meta}}})
        if kind == "parent":
            ids = spec.get("parent") or []
            return _Resp({"hits": {"hits": [{"_id": i, "_source": {"chunk_id": i}} for i in ids]}})
        if kind == "kw":
            return _Resp({"hits": {"hits": [{"_id": i, "highlight": hl} for i, hl in spec.get("kw") or []]}})
        return _Resp({"hits": {"hits": [_es_hit(h) for h in spec.get(kind) or []]}})

    @staticmethod
    def _kind(method: str, path: str, body) -> str:
        if path in ("/", ""):
            return "ping"
        if "_alias" in path:
            return "alias"
        if path.endswith("/_mapping"):
            return "mapping"
        text = json.dumps(body or {}, ensure_ascii=False)
        if '"parent_id"' in text and '"terms"' in text and '"_source": ["chunk_id"]' in text:
            return "parent"
        if '"ids"' in text:
            return "kw"
        if '"knn"' in text:
            return "knn"
        if '"record_identity_values"' in text and '"must"' not in text:
            return "exact"
        return "bm25"


def embed_meta() -> dict:
    """埋め込みの偽物（Ollama・`EMBED_DIM` 次元）と一致する索引の `_meta`。"""
    from sherpa import embeddings
    return {"embed_provider": "ollama", "embed_model": embeddings._MODELS["ollama"][0], "dim": EMBED_DIM,
            "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}


class _FakeOpener:
    """埋め込みの送信（`sherpa.llm` の opener）の偽物。本文の SHA-256 から決まる小さなベクトルを返す（`embed: "fail"` は失敗）。"""

    def __init__(self, world: "World"):
        self.w = world

    def open(self, req, timeout=None):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        body = json.loads(req.data) if getattr(req, "data", None) else None
        self.w.log("http", url, body)
        if self.w.spec.get("embed") == "fail" or not url.startswith(OLLAMA_BASE):
            raise http_error("refused")
        texts = (body or {}).get("input") or []
        data = [{"index": i, "embedding": [(b - 128) / 128 for b in hashlib.sha256(t.encode()).digest()[:EMBED_DIM]]}
                for i, t in enumerate(texts)]
        return _Resp({"data": data})


class _Record(dict):
    def data(self):
        return dict(self)

    def value(self, key=0):
        return list(self.values())[key] if isinstance(key, int) else self[key]


class _Result:
    def __init__(self, rows: list):
        self._rows = [_Record(r) for r in rows]

    def __iter__(self):
        return iter(self._rows)

    def single(self, strict: bool = False):
        return self._rows[0] if self._rows else None

    def data(self):
        return [dict(r) for r in self._rows]

    def values(self):
        return [list(r.values()) for r in self._rows]

    def peek(self):
        return self._rows[0] if self._rows else None

    def consume(self):
        return None

    def fetch(self, n):
        out, self._rows = self._rows[:n], self._rows[n:]
        return out


def _neo_error(kind: str) -> BaseException:
    from neo4j.exceptions import ClientError, ServiceUnavailable
    if kind == "unavailable":
        return ServiceUnavailable("graph down (fake)")
    if kind == "timeout":
        class _Timeout(ClientError):
            code = "Neo.ClientError.Transaction.TransactionTimedOut"
        return _Timeout("fake timeout")
    return ClientError("fake internal error")


def _neo_rows(rows):
    """ケースの行。`"ERA_OK"`・`"ERA_OLD"` は世代の確かめの行にする。"""
    if rows in ("ERA_OK", "ERA_OLD"):
        from sherpa.ingest import world_neo4j
        return [{"c": 1, "era": world_neo4j.GRAPH_SCHEMA_ERA if rows == "ERA_OK" else "old-era"}]
    return rows


class _FakeSession:
    def __init__(self, world: "World"):
        self.w = world

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        return None

    def run(self, query, parameters=None, **kw):
        params = {**(parameters or {}), **kw}
        q = " ".join(str(getattr(query, "text", query)).split())
        self.w.log("neo4j", q[:70] + "…" + hashlib.sha1(q.encode()).hexdigest()[:8],
                   {k: params[k] for k in sorted(params)})
        for rule in self.w.spec.get("neo") or []:
            if all(part in q for part in rule[0].split("&&")):
                if isinstance(rule[1], dict) and "raise" in rule[1]:
                    raise _neo_error(rule[1]["raise"])
                return _Result(_neo_rows(rule[1]))
        return _Result([])

    def execute_read(self, fn, *a, **kw):
        return fn(self, *a, **kw)


class _FakeDriver:
    def __init__(self, world: "World"):
        self.w = world

    def session(self, **kw):
        if (self.w.spec.get("neo_open") or "") == "unavailable":
            raise _neo_error("unavailable")
        return _FakeSession(self.w)

    def close(self):
        return None


class _LogCapture(logging.Handler):
    def __init__(self, world: "World"):
        super().__init__(logging.INFO)
        self.w = world

    def emit(self, record: logging.LogRecord) -> None:
        self.w.logs.append([record.levelname, self.w.norm.text(record.getMessage())])


def _recording_popen(world: "World"):
    real = subprocess.Popen

    class _Popen(real):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **kw):
            argv = [str(x) for x in args] if isinstance(args, (list, tuple)) else [str(args)]
            if argv and argv[0].endswith("/rg"):
                argv[0] = "rg"
            line = re.sub(r"\.tmp-[0-9a-f]{32}", ".tmp-<R>", re.sub(r"--fd \d+", "--fd <FD>", " ".join(argv)))
            world.log("proc", line, kw.get("cwd"))
            if argv[0] == "rg" and world.spec.get("rg") == "missing":
                raise FileNotFoundError(2, "No such file or directory (fake)", "rg")
            super().__init__(args, *a, **kw)

    return _Popen


_SESSION_DIR: list[Path] = []


def _session_dir() -> Path:
    """このプロセスの一時フォルダ（ケースごとの資料フォルダの親。終わるまで消さない＝inode を使い回さない）。"""
    if not _SESSION_DIR:
        d = Path(os.path.realpath(tempfile.mkdtemp(prefix="read-tools-golden-")))
        atexit.register(shutil.rmtree, d, True)
        _SESSION_DIR.append(d)
    return _SESSION_DIR[0]


class World:
    """1 ケースの外の世界。資料フォルダ・派生領域・偽の外部境界を持ち、呼ばれた順に `events` へ記録する。"""

    def __init__(self, spec: dict):
        self.spec = spec
        n = len(list(_session_dir().iterdir()))
        self.base = _session_dir() / f"c{n}"
        self.kb = self.base / "kb"
        self.wd = self.kb / WORLD
        self.derived = self.base / "derived"
        self.norm = _Norm(self.base)
        self.events: list = []
        self.logs: list = []
        self.clock = _Clock(spec.get("clock") or {})

    def log(self, *event: Any) -> None:
        self.events.append(self.norm(list(event)))

    def path(self, rel: str) -> Path:
        return self.base / rel


def _materialize(w: World) -> None:
    """ケースの資料（`files`）・派生の rag.md／md（`rag`・`md`）・symlink を置き、更新時刻を固定する。"""
    import _read_tools_golden_docs as docs
    w.wd.mkdir(parents=True)
    places = [(w.wd, w.spec.get("files") or {}), (w.derived / WORLD / "rag", w.spec.get("rag") or {}),
              (w.derived / WORLD / "md", w.spec.get("md") or {}), (w.derived / WORLD / "archives", w.spec.get("archives") or {})]
    for root, files in places:
        for rel, content in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, dict):
                docs.build(p, content)
            else:
                p.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    for rel, target in (w.spec.get("symlinks") or {}).items():
        p = w.base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.symlink_to(target)
    for rel, target in (w.spec.get("hardlinks") or {}).items():
        os.link(w.wd / target, w.wd / rel)
    for rel, mode in (w.spec.get("chmod") or {}).items():
        os.chmod(w.wd / rel, mode)
    for rel in w.spec.get("fifos") or []:
        os.mkfifo(w.wd / rel)
    for dirpath, _dirs, names in os.walk(w.base):
        for nm in names:
            p = Path(dirpath) / nm
            if not p.is_symlink() and p.is_file():
                os.utime(p, (_MTIME, _MTIME))


def _env(w: World) -> dict:
    env = {"SHERPA_KB_DIR": str(w.kb), "SHERPA_DERIVED_DIR": str(w.derived), "ES_URL": ES_BASE,
           "NEO4J_URI": "bolt://neo4j-fake.test:7687", "SHERPA_POWERSHELL_BIN": "/nonexistent/sherpa-no-powershell",
           "SHERPA_SOFFICE_BIN": "/nonexistent/sherpa-no-soffice", "CODEX_HOME": "/nonexistent/sherpa-test-codex-home",
           "SHERPA_MCP_PATH_RULES": json.dumps({WORLD: w.spec.get("rules") or []}, ensure_ascii=False)}
    if w.spec.get("rules") == "unavailable":
        del env["SHERPA_MCP_PATH_RULES"]
    if not w.spec.get("embed"):
        env["SHERPA_DISABLE_EMBED"] = "1"
    env.update(w.spec.get("env") or {})
    return {k: v for k, v in env.items() if v is not None}


def _settings(w: World) -> dict:
    s = {"embed_provider": "ollama", "ollama_embed_url": OLLAMA_BASE, "ollama_allowlist": ["ollama-fake.test:11434"]}
    s.update(w.spec.get("settings") or {})
    return s


def _install(w: World, p: _Patches) -> None:
    """外部境界の偽物を入れる。"""
    import neo4j
    import psycopg

    from sherpa import llm, path_rules, store
    es = FakeEs(w, w.spec.get("es"))
    p.set(urllib.request, "urlopen", es.urlopen)
    opener = _FakeOpener(w)
    p.set(llm, "_NO_REDIRECT_OPENER", opener)
    p.set(llm, "_NO_REDIRECT_NO_PROXY_OPENER", opener)
    p.set(neo4j.GraphDatabase, "driver", lambda *a, **k: _FakeDriver(w))
    settings = _settings(w)
    p.set(store, "get_system_settings", lambda **kw: dict(settings))
    p.set(store, "_read_system_settings_fresh", lambda **kw: dict(settings))
    p.set(store, "get_settings", lambda *a, **kw: {})
    p.set(store, "get_world", lambda *a, **kw: None)
    p.set(store, "get_world_root", lambda *a, **kw: None)

    def pg_connect(*a, **k):
        w.log("pg.connect")
        raise psycopg.OperationalError("database unavailable (fake)")

    p.set(psycopg, "connect", pg_connect)
    from sherpa.store import db as store_db
    # 前の試験が DB を使った後でも、DB に一度もつないでいない状態（スキーマ未適用・接続の溜まり無し）から流す
    p.set(store_db, "_inited", False)
    p.set(store_db, "_PG_POOL", None)
    from sherpa import metering
    p.set(metering, "record", lambda *a, **kw: None)  # 単体の試験の土台（conftest）と同じく、利用量の記録は DB へ書かない
    p.set(time, "monotonic", _traced_clock(w) if w.spec.get("trace") else w.clock.monotonic)
    p.set(time, "sleep", lambda s: None)
    p.set(subprocess, "Popen", _recording_popen(w))
    from sherpa import layer as layer_mod
    from sherpa.ingest.analyzers import registry
    p.set(registry, "_ANALYZERS", registry._UPSTREAM_ANALYZERS)
    p.set(layer_mod, "CODE_EXT", frozenset().union(*(a.extensions for a in registry._UPSTREAM_ANALYZERS)))
    p.set(path_rules, "_last_good", None)
    p.set(path_rules, "_fail_until", 0.0)
    for target, value in (w.spec.get("consts") or {}).items():
        mod_name, attr = target.rsplit(".", 1)
        p.set(importlib.import_module(mod_name), attr, value)
    for target, kind in (w.spec.get("faults") or {}).items():
        mod_name, attr = target.rsplit(".", 1)
        mod = importlib.import_module(mod_name)

        def _fail(*a, _t=target, _k=kind, **k):
            w.log("fault", _t)
            if _k == "oserror":
                raise OSError(5, "I/O error (fake)")
            if _k == "none":
                return None
            raise RuntimeError(f"fault injected ({_t})")

        p.set(mod, attr, _fail)


class _CloseFails:
    def close(self):
        raise OSError(5, "close failed (fake)")


def _os_faults(w: World, p: _Patches) -> None:
    """`os_fault: {"name": 部分文字列, "kind": open|fstat|inode|fdopen}` の名前を開くときだけ OS の呼び出しを失敗させる。"""
    spec = w.spec.get("os_fault")
    if not spec:
        return
    import stat as stat_mod
    real_open, real_fstat, real_fdopen, real_close = os.open, os.fstat, os.fdopen, os.close
    marked: set = set()

    def _open(path, flags, mode=0o777, *, dir_fd=None):
        if spec["name"] in str(path):
            w.log("fault", "os.open", spec["kind"])
            if spec["kind"] == "open":
                raise OSError(13, "Permission denied (fake)")
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            marked.add(fd)
            return fd
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def _fstat(fd):
        st = real_fstat(fd)
        if fd in marked and spec["kind"] in ("fstat", "inode"):
            fields = list(st)
            if spec["kind"] == "fstat":
                fields[0] = stat_mod.S_IFIFO | 0o644
            else:
                fields[1] = st.st_ino + 1
            return os.stat_result(fields)
        return st

    def _fdopen(fd, *a, **k):
        if fd in marked and spec["kind"] == "fdopen":
            raise OSError(24, "Too many open files (fake)")
        return real_fdopen(fd, *a, **k)

    def _close(fd):
        real_close(fd)
        if fd in marked:
            marked.discard(fd)
            if spec["kind"] == "fdopen":
                raise OSError(9, "Bad file descriptor (fake)")

    p.set(os, "open", _open)
    p.set(os, "fstat", _fstat)
    p.set(os, "fdopen", _fdopen)
    p.set(os, "close", _close)


def _traced_clock(w: World):
    def monotonic() -> float:
        w.log("t")
        return w.clock.monotonic()
    return monotonic


class _FaultReader(io.BufferedReader):
    """`read` が `fail_at` 回目から `OSError` になる読み口（読み取りの途中の失敗）。"""

    def __init__(self, raw, w: World, counter: list, fail_at: int):
        super().__init__(raw)
        self._w, self._counter, self._fail_at = w, counter, fail_at

    def read(self, *a):
        self._counter[0] += 1
        if self._counter[0] >= self._fail_at:
            self._w.log("fault", "read", self._counter[0])
            raise OSError(5, "I/O error (fake)")
        return super().read(*a)


def _io_trace(w: World, p: _Patches) -> None:
    """`trace`: 一時フォルダの下を `io.open` で開いた順（`open`）と、その fd への `os.fstat`（`fstat`）を記す。
    `io_fault: {"name": 部分文字列, "kind": read|fstat, "at": n}` は、その名前の n 回目の読み取り／fstat を失敗させる。"""
    fault = w.spec.get("io_fault")
    if not (w.spec.get("trace") or fault):
        return
    real_open, real_fstat = io.open, os.fstat
    base = str(w.base)
    fds: dict = {}
    counter = [0]

    def _open(file, mode="r", *a, **k):
        name = os.fspath(file) if isinstance(file, (str, os.PathLike)) else None
        if not (isinstance(name, str) and name.startswith(base)):
            return real_open(file, mode, *a, **k)
        if w.spec.get("trace"):
            w.log("open", name)
        if fault and fault["kind"] == "read" and fault["name"] in name and mode == "rb":
            f = _FaultReader(io.FileIO(name, "rb"), w, counter, fault["at"])
        else:
            f = real_open(file, mode, *a, **k)
        fds[f.fileno()] = name
        return f

    def _same(fd, name) -> bool:
        """閉じた後に同じ番号を別のファイルが使っていないか（fd の番号は使い回される）。"""
        try:
            return real_fstat(fd).st_ino == os.stat(name).st_ino
        except OSError:
            return False

    def _fstat(fd):
        name = fds.get(fd) if isinstance(fd, int) else None
        if name is not None and _same(fd, name):
            if w.spec.get("trace"):
                w.log("fstat", name)
            if fault and fault["kind"] == "fstat" and fault["name"] in name:
                counter[0] += 1
                if counter[0] >= fault["at"]:
                    w.log("fault", "fstat", counter[0])
                    raise OSError(5, "I/O error (fake)")
        return real_fstat(fd)

    p.set(io, "open", _open)
    p.set(os, "fstat", _fstat)


def _compact_events(events: list) -> list[str]:
    """1 件 1 行の文にし、続けて時計を呼んだ回数は `t*n` にまとめる。"""
    out: list[str] = []
    for ev in events:
        line = " ".join("" if x is None else str(x) for x in ev).replace(f"<BASE>/kb/{WORLD}/", "kb:")
        line = line.replace(f"<BASE>/derived/{WORLD}/", "derived:").rstrip()
        if line == "t" and out and re.fullmatch(r"t\*\d+", out[-1]):
            out[-1] = f"t*{int(out[-1][2:]) + 1}"
        else:
            out.append("t*1" if line == "t" else line)
    return out


def _grep_record(w: World, call: dict) -> dict:
    """`grep_search` を 1 回呼び、戻り値・`truncated_docs`・`stats`・時計を呼んだ回数・この呼び出しの間の `events` を持つ。
    `digest` は戻り値と `events` を SHA-256 と件数に縮める（期限を順に振る組の期待値を小さく保つ）。"""
    grep_tool = importlib.import_module("sherpa.grep_tool")
    kw = dict(call["grep"])
    query = kw.pop("query")
    kw.setdefault("scope_paths", importlib.import_module("sherpa.scope_sel").ALL)  # 指定の無い呼び出しは全体（明示）
    if "clock" in call:
        w.clock.jump_after = call["clock"]
    w.clock.calls = 0
    start = len(w.events)
    truncated: list = []
    stats: dict = {}
    rec: dict = {}
    try:
        hits = grep_tool.grep_search(query, WORLD, truncated_docs=truncated, stats=stats, **kw)
        rec["ret"] = w.norm(hits)
    except Exception as e:  # noqa: BLE001
        rec["raise"] = f"{type(e).__name__}: {w.norm.text(str(e))}"
    rec.update(truncated_docs=w.norm(truncated), stats=w.norm(stats), clock=w.clock.calls,
               events=_compact_events(w.events[start:]))
    del w.events[start:]
    if call.get("digest"):
        full = json.dumps(rec, ensure_ascii=False)
        rec = {"at": call.get("clock"), "sha256": hashlib.sha256(full.encode("utf-8")).hexdigest(),
               "hits": len(rec["ret"]) if "ret" in rec else None, "raise": "raise" in rec,
               "deadline_exceeded": stats.get("deadline_exceeded", False), "clock": rec["clock"]}
    return rec


def _arg(w: World, v: Any) -> Any:
    """呼び出しの引数の印（`{"$path": 相対}`・`{"$stat": 相対}`・`{"$open": 相対}`・`{"$bytes": 文}`・`"$W"`・`"$badclose"`）を実物にする。"""
    if v == "$W":
        return WORLD
    if v == "$badclose":
        return _CloseFails()
    if v == "$ALL":
        return importlib.import_module("sherpa.scope_sel").ALL
    if isinstance(v, str) and v.startswith("$K:"):
        return getattr(tools(), {"head": "_FILE_HEAD_KINDS", "xlsx": "_XLSX_KINDS"}[v[3:]])
    if isinstance(v, dict) and len(v) == 1:
        (k, rel), = v.items()
        if k == "$path":
            return w.path(rel)
        if k == "$stat":
            return os.stat(w.path(rel))
        if k == "$open":
            return open(w.path(rel), "rb")
        if k == "$bytes":
            return rel.encode("utf-8")
        if k == "$set":
            return set(rel)
    if isinstance(v, list):
        return [_arg(w, x) for x in v]
    return v


def _call(w: World, call: dict) -> Any:
    t = tools()
    if "pop" in call:
        return {"scores": t.pop_hit_scores(), "ranks": t.pop_hit_ranks()}
    if "tool" in call:
        kw = {k: _arg(w, v) for k, v in (call.get("kw") or {}).items()}
        sp = call["scope"] if call.get("scope") is not None else importlib.import_module("sherpa.scope_sel").ALL  # 指定の無い呼び出しは全体（明示）
        return t.run_tool(call["tool"], _arg(w, call.get("args")), WORLD, sp, **kw)
    fn = getattr(t, call["fn"])
    return fn(*[_arg(w, a) for a in call.get("args") or []], **{k: _arg(w, v) for k, v in (call.get("kw") or {}).items()})


def _call_record(w: World, call: dict) -> dict:
    if "grep" in call:
        return _grep_record(w, call)
    try:
        return {"ret": w.norm(_call(w, call))}
    except Exception as e:  # noqa: BLE001
        return {"raise": f"{type(e).__name__}: {w.norm.text(str(e))}"}


def _call_counting_unclosed(w: World, call: dict) -> dict:
    """1 回の呼び出しの記録に、閉じられずに捨てられたファイルの数（`unclosed`）を足す。前に流れた試験の捨てたファイルは数えない。"""
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        rec = _call_record(w, call)
        gc.collect()
    rec["unclosed"] = sum(1 for c in caught if issubclass(c.category, ResourceWarning))
    return rec


def case_run(spec: dict) -> dict:
    """1 ケースを流して記録を返す（差し替え・環境変数・控えた点数と順位は必ず元へ戻す）。"""
    t = tools()
    w = World(spec)
    saved_env = dict(os.environ)
    p = _Patches()
    handler = _LogCapture(w)
    logger = logging.getLogger("sherpa")
    old_level = logger.level
    t.pop_hit_scores()
    t.pop_hit_ranks()
    try:
        for k in list(os.environ):
            if k.startswith(_ENV_PREFIXES):
                del os.environ[k]
        _materialize(w)
        os.environ.update(_env(w))
        _install(w, p)
        _os_faults(w, p)
        _io_trace(w, p)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        out = []
        for call in spec["calls"]:
            out.append(_call_counting_unclosed(w, call) if spec.get("unclosed") else _call_record(w, call))
        state = {"scores": w.norm(t.pop_hit_scores()), "ranks": w.norm(t.pop_hit_ranks())}
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        p.undo()
        os.environ.clear()
        os.environ.update(saved_env)
        t.pop_hit_scores()
        t.pop_hit_ranks()
    return {"calls": out, "state": state, "events": w.events, "logs": w.logs}


def case_payload(name: str) -> dict:
    _clear_ocr_pending_cache()
    return case_run(_spec(name))


def _clear_ocr_pending_cache() -> None:
    """OCR の未処理の数の使い回しを空にする（前に流れたケースの数を引き継がない）。"""
    try:
        from sherpa import grep_ocr
    except ImportError:
        return
    getattr(grep_ocr, "_pending_cache", {}).clear()


def golden_path(name: str) -> Path:
    return GOLDEN_DIR / f"{name}.json"


def read_golden(name: str) -> dict | None:
    p = golden_path(name)
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def write_golden(name: str, payload: dict) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    golden_path(name).write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def same(a: Any, b: Any) -> bool:
    """鍵の並びと整数・小数の別まで含めて同じか。"""
    return json.dumps(a, ensure_ascii=False) == json.dumps(b, ensure_ascii=False)


def diff_lines(old: Any, new: Any, name: str) -> list[str]:
    a = json.dumps(old, ensure_ascii=False, indent=1).splitlines()
    b = json.dumps(new, ensure_ascii=False, indent=1).splitlines()
    return [line.rstrip("\n") for line in difflib.unified_diff(a, b, f"old/{name}", f"new/{name}", n=2, lineterm="")]


def import_check(repo: Path) -> None:
    """`repo` の sherpa が読まれていることを確かめる（比べる側の木の取り違えを防ぐ）。"""
    import sherpa
    for mod in (sherpa, importlib.import_module("sherpa.parts.read.kb_tools")):
        if not Path(mod.__file__).resolve().is_relative_to(repo.resolve()):
            raise SystemExit(f"{mod.__name__} が {repo} から読まれていません: {mod.__file__}")
