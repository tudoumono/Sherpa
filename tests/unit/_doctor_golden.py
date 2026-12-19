"""環境の診断（部品 `scripts.doctor_parts`）の出力を固定する補助（検査本体を部品へ分ける前後で出力が変わらないことの網）。

試験（test_doctor_golden.py）と期待値の作り直し・比べ（scripts/golden/doctor_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- ケース（`_doctor_golden_cases`）: 設定（system_settings の行・有効な利用者の行）と外の世界の応答を合成で決め、
  `run_all`・`format_report`・`main` の終了コード、または検査の関数 1 つを呼ぶ。
- 差し替えるのは外部境界だけ: Postgres（`psycopg.connect`）・Neo4j（`neo4j.GraphDatabase.driver`）・ES（`urllib.request.urlopen`）・
  Ollama と OpenAI への送信（`sherpa.llm` の 3xx を追わない opener）・`shutil.which`・`subprocess.run`・道具の導入状況
  （`sherpa.required_tools.snapshot`＝機械の状態）・環境変数・`CODEX_HOME`。検査本体の中の関数は差し替えない。
- 持つ値: 戻り値の全体（`CheckResult` は `[id, label, status, detail]`）と、外部境界の呼ばれた順の記録・ログの記録
  （root に付けた記録用のハンドラが受け取った本文＝伏せ字の掛け外しが出る）・ログの差し替えが元に戻ったか。
"""
from __future__ import annotations

import contextlib
import dataclasses
import difflib
import http.client
import importlib
import io
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "doctor"
RUN_ALL_GOLDEN = GOLDEN_DIR / "run_all.json"
FUNCTIONS_GOLDEN = GOLDEN_DIR / "functions.json"

# 守ること: ケースの中ではこの接頭辞の環境変数を全部外し、ケースが決めた値だけを置く。
_ENV_PREFIXES = ("SHERPA_", "OPENAI_", "AZURE_", "OLLAMA_", "CODEX_", "ES_", "NEO4J_", "PG", "DATABASE_URL",
                 "PROBE_CLOUD", "GEMINI_", "AWS_", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy",
                 "https_proxy", "no_proxy", "CHROME_PATH")
_BASE_ENV = {"SHERPA_POWERSHELL_BIN": "/nonexistent/sherpa-no-powershell"}
FAKE_CODEX = "/nonexistent-fake-codex/bin/codex"
_TMP_RE = re.compile(r"/[^\s'\"]*?(sherpa-doctor-sandbox-|doctor-golden-home-)[A-Za-z0-9_]+")
_MISSING = object()


class _Parts:
    """診断の部品の名前を、それを持つ下位モジュールの今の値で読む（名前の置き場所は 1 つだけ）。"""

    def __getattr__(self, name: str):
        for sub in ("base", "stores", "consumption", "cloud_probe", "ollama_probe", "codex_checks", "runner"):
            module = importlib.import_module(f"scripts.doctor_parts.{sub}")
            if name in vars(module):
                return vars(module)[name]
        raise AttributeError(name)


def doctor():
    return _Parts()


# ---- 応答の偽物 ----

def make_exc(kind: str) -> BaseException:
    """外の世界の失敗を種類の名前から作る（`refused`・`timeout`・`dns`・`http:<code>`・`auth:<文>`・`oserror:<文>`・`runtime:<文>`）。"""
    if kind == "refused":
        return urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
    if kind == "timeout":
        return socket.timeout("timed out")
    if kind == "dns":
        return urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided"))
    if kind.startswith("http:"):
        return urllib.error.HTTPError("http://example.invalid/", int(kind[5:]), "error", {}, io.BytesIO(b"{}"))
    name, _, text = kind.partition(":")
    return {"auth": PermissionError, "oserror": OSError, "runtime": RuntimeError, "value": ValueError}[name](text)


class _Resp:
    def __init__(self, payload: bytes):
        self._p = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *a):
        return self._p


def _payload(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    return json.dumps(value).encode()


def _answer(value: Any):
    if isinstance(value, dict) and set(value) == {"raise"}:
        raise make_exc(value["raise"])
    return _Resp(_payload(value))


def _norm(value: Any) -> Any:
    if isinstance(value, str):
        return _TMP_RE.sub("<tmp>", value)
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    return value


class _Patches:
    def __init__(self):
        self._undo: list[Callable[[], None]] = []

    def set(self, obj: Any, name: str, value: Any) -> None:
        if isinstance(obj, types.ModuleType) or not hasattr(obj, "__dict__"):
            raw = getattr(obj, name, _MISSING)
        else:
            raw = vars(obj).get(name, _MISSING)
        setattr(obj, name, value)
        if raw is _MISSING:
            self._undo.append(lambda: delattr(obj, name))
        else:
            self._undo.append(lambda: setattr(obj, name, raw))

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return [dict(r) for r in self._rows]

    def fetchone(self):
        return dict(self._rows[0]) if self._rows else None


class _FakePg:
    def __init__(self, world: "World"):
        self.world = world

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.world.log("pg.execute", text)
        low = text.lower()
        for table in self.world.spec.get("pg_fail_tables", ()):
            if table in low:
                raise RuntimeError(f"permission denied for table {table} (password=hunter2-fake)")
        if "from ingest_workers" in low:
            return _FakeCursor([] if self.world.spec.get("answer_worker") == "down" else [{"?column?": 1}])
        if "from system_settings" in low:
            return _FakeCursor([{"key": k, "value": v} for k, v in self.world.spec.get("settings", {}).items()])
        if "join user_settings" in low:
            return _FakeCursor(self.world.spec.get("users", []))
        if "from api_keys" in low:
            return _FakeCursor([{"open": bool(self.world.spec.get("ext_jobs"))}])
        return _FakeCursor([])


class _FakeNeo4j:
    def __init__(self, world: "World"):
        self.world = world

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def verify_connectivity(self):
        self.world.log("neo4j.verify_connectivity")
        state = self.world.spec.get("neo4j", "ok")
        if state != "ok":
            raise make_exc(state)


class _FakeOpener:
    """Ollama・OpenAI への送信（`sherpa.llm` の opener）の偽物。URL の部分一致で応答を選ぶ。"""

    def __init__(self, world: "World", name: str):
        self.world, self.name = world, name

    def open(self, req, timeout=None):
        if isinstance(req, urllib.request.Request):
            url, data = req.full_url, req.data
            headers = sorted(k.lower() for k, _ in req.header_items())
        else:
            url, data, headers = str(req), None, []
        body = json.loads(data) if data else None
        model = body.get("model") if isinstance(body, dict) else None
        self.world.log("http", self.name, "POST" if data else "GET", url, model, headers, timeout)
        for part, value in self.world.spec.get("http", ()):
            if part in url:
                return _answer(value)
        raise make_exc("refused")


@dataclasses.dataclass
class _Proc:
    returncode: int
    stdout: str
    stderr: str


class World:
    """1 ケースの外の世界。`spec` の応答を返し、呼ばれた順に `events` へ記録する。"""

    def __init__(self, spec: dict):
        self.spec = spec
        self.events: list[list] = []

    def log(self, *event: Any) -> None:
        self.events.append(_norm(list(event)))

    def pg_connect(self, *args, **kw):
        self.log("pg.connect", {k: kw[k] for k in sorted(kw) if k != "row_factory"})
        state = self.spec.get("pg", "ok")
        if state != "ok":
            raise make_exc(state)
        return _FakePg(self)

    def neo4j_driver(self, *args, **kw):
        self.log("neo4j.driver", sorted(kw))
        return _FakeNeo4j(self)

    def urlopen(self, url, timeout=None, **kw):
        url = url.full_url if isinstance(url, urllib.request.Request) else str(url)
        path = urllib.parse.urlsplit(url)
        self.log("es.urlopen", path.path + (f"?{path.query}" if path.query else ""), timeout)
        es = self.spec.get("es", {})
        if "_cat/plugins" in url:
            return _answer(es.get("plugins", [{"component": "analysis-kuromoji"}]))
        return _answer(es.get("root", {"version": {"number": "8.19.20"}}))

    def which(self, name, *a, **k):
        found = FAKE_CODEX if name == "codex" and self.spec.get("codex") else None
        self.log("which", name, found)
        return found

    def run(self, argv, *a, **kw):
        argv = [str(x) for x in argv]
        self.log("subprocess.run", argv, {k: kw[k] for k in sorted(kw) if k in ("timeout", "text", "capture_output")},
                 "env" in kw)
        codex = self.spec.get("codex") or {}
        key = {"--version": "version", "login": "login", "sandbox": "sandbox"}.get(argv[1] if len(argv) > 1 else "")
        answer = codex.get(key) if argv[0] == "codex" and key else None
        if answer is None:
            return _Proc(127, "", "not found")
        if answer == "timeout":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"), stderr=b"sandbox stalled\nmore")
        if isinstance(answer, str):
            raise make_exc(answer)
        rc, out, err = answer
        return _Proc(rc, out, err)

    def http_connection(self, host, port, timeout=None):
        """道具のサーバー（HTTP の窓口）への接続。`spec["mcp_http"]` が `down` なら接続を断り、`other` なら窓口でないものが 200 で答える。"""
        world = self
        mode = world.spec.get("mcp_http", "ok")

        class _Conn:
            path = ""

            def request(self, method, path, *a, **k):
                world.log("mcp.http", method, path, timeout)
                self.path = path
                if mode == "down":
                    raise ConnectionRefusedError(61, "Connection refused")

            def getresponse(self):
                if mode == "other":
                    return types.SimpleNamespace(status=200, getheader=lambda name: None, read=lambda n=-1: b"ok")
                body = b'{"error":"invalid_key"}' if self.path == "/close" else b"{}"
                auth = 'Bearer error="invalid_token"' if self.path == "/mcp" else None
                return types.SimpleNamespace(status=401, getheader=lambda name: auth, read=lambda n=-1: body)

            def close(self):
                pass
        return _Conn()

    def tools_snapshot(self, force: bool = False):
        self.log("required_tools.snapshot", force)
        tools = self.spec.get("tools", [])
        if tools == "raise":
            raise RuntimeError("tool scan failed")
        return [dict(r) for r in tools]

    def store_read(self, name: str):
        def _read(*a, **k):
            self.log("store." + name)
            return {}
        return _read


class _LogTap(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.seen: list[list] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.seen.append([record.name, record.levelname, _norm(record.getMessage()),
                          record.exc_info is not None, record.stack_info is not None])


_FAULT_TYPES = {"RuntimeError": RuntimeError, "TypeError": TypeError, "ValueError": ValueError}


def _faulty(real: Callable, mode: str) -> Callable:
    """依存先（sherpa の関数）を壊れた設定のときの形で失敗させる（`always`・`rows`＝第 1 引数が None 以外・`default`＝None のとき・
    `empty`＝空文字を返す）。検査本体の失敗に倒す分岐のうち、本物の依存先が合成の設定では投げない所だけに使う。"""
    when, _, exc_name = mode.partition(":")
    exc = _FAULT_TYPES[exc_name or "RuntimeError"]

    def _wrapped(*args, **kw):
        first = args[0] if args else kw.get("settings")
        if when == "empty":
            return ""
        if when == "always" or (when == "rows" and first is not None) or (when == "default" and first is None):
            raise exc("fault injected (sk-test-FAKE-fault-0000000000000000)")
        return real(*args, **kw)
    return _wrapped


@contextlib.contextmanager
def world(spec: dict):
    """`spec` の外の世界を組み、終わったら差し替えと環境変数を全部戻す。"""
    import neo4j
    import psycopg

    from sherpa import llm, required_tools, store
    from sherpa.providers.codex import sandbox

    w = World(spec)
    patches = _Patches()
    saved_env = dict(os.environ)
    home = tempfile.mkdtemp(prefix="doctor-golden-home-")
    if spec.get("codex_auth_json"):
        Path(home, "auth.json").write_text("{}", encoding="utf-8")
    for name in [n for n in os.environ if n.startswith(_ENV_PREFIXES)]:
        del os.environ[name]
    os.environ.update(_BASE_ENV)
    os.environ["CODEX_HOME"] = home
    os.environ.update(spec.get("env", {}))
    root = logging.getLogger()
    tap, saved_level = _LogTap(), root.level
    root.addHandler(tap)
    root.setLevel(logging.WARNING)
    w.logs = tap.seen
    try:
        patches.set(psycopg, "connect", w.pg_connect)
        patches.set(neo4j.GraphDatabase, "driver", w.neo4j_driver)
        patches.set(urllib.request, "urlopen", w.urlopen)
        patches.set(llm, "_NO_REDIRECT_OPENER", _FakeOpener(w, "opener"))
        patches.set(llm, "_NO_REDIRECT_NO_PROXY_OPENER", _FakeOpener(w, "opener_no_proxy"))
        # 期待値には macOS での Codex のリンク探索も含む。
        patches.set(sandbox, "sys", types.SimpleNamespace(**{**vars(sys), "platform": "darwin"}))
        patches.set(shutil, "which", w.which)
        patches.set(subprocess, "run", w.run)
        patches.set(http.client, "HTTPConnection", w.http_connection)
        patches.set(required_tools, "snapshot", w.tools_snapshot)
        patches.set(store, "get_system_settings", w.store_read("get_system_settings"))
        patches.set(store, "_read_system_settings_fresh", w.store_read("_read_system_settings_fresh"))
        for target, mode in spec.get("faults", {}).items():
            mod_name, attr = target.rsplit(".", 1)
            mod = importlib.import_module(f"sherpa.{mod_name}")
            patches.set(mod, attr, _faulty(getattr(mod, attr), mode))
        yield w
    finally:
        patches.undo()
        root.removeHandler(tap)
        root.setLevel(saved_level)
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(home, ignore_errors=True)


# ---- 値の書き出し ----

def plain(value: Any) -> Any:
    """戻り値を JSON にできる形へ（`CheckResult` は `[id, label, status, detail]`・tuple は list）。鍵は並べ替えない。"""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return [value.id, value.label, value.status, value.detail]
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, set):
        return sorted(plain(v) for v in value)
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return f"<{type(value).__name__}>"


class Lazy:
    """ケースの引数のうち、ケースを流すときに作る値（例外・`CheckResult` の列）。`make(doctor モジュール)` を呼ぶ。"""

    def __init__(self, make: Callable[[Any], Any]):
        self.make = make


def _resolve(value: Any, dc) -> Any:
    if isinstance(value, Lazy):
        return value.make(dc)
    if isinstance(value, list):
        return [_resolve(v, dc) for v in value]
    if isinstance(value, dict):
        return {k: _resolve(v, dc) for k, v in value.items()}
    return value


def _callhandlers_restored(before) -> bool:
    return logging.Logger.callHandlers is before


def run_all_payload(spec: dict) -> dict:
    """`run_all`・`format_report`・`main` を 1 つの外の世界で流した結果。"""
    dc = doctor()
    before = logging.Logger.callHandlers
    with world(spec) as w:
        results = dc.run_all(probe_cloud=spec.get("probe_cloud", False))
        report = dc.format_report(results)
        events, logs = list(w.events), list(w.logs)
        restored = _callhandlers_restored(before)
        os.environ.pop("PROBE_CLOUD", None)
        if spec.get("probe_cloud"):
            os.environ["PROBE_CLOUD"] = "1"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = dc.main([])
    return {"results": plain(results), "report": report, "exit": code,
            "main_stdout_is_report": out.getvalue() == report + "\n",
            "events": events, "logs": logs, "log_redaction_restored": restored}


def _call(fn: Callable, args: list, kwargs: dict, dc) -> dict:
    try:
        return {"return": plain(fn(*_resolve(args, dc), **_resolve(kwargs, dc)))}
    except Exception as e:   # 期待値に残す（投げないはずの関数が投げたら差になる）
        return {"raised": type(e).__name__}


_PROBE_LOGGERS = ("sherpa.health", "sherpa", "httpx.client", "httpcore", "sherpaish", "other.lib")


def _log_probe(redaction) -> list:
    """ログの伏せ字を入れ子で掛けて外す間に、対象と対象外のロガーへ出し、差し替えの有無を段ごとに残す。"""
    original = logging.Logger.callHandlers
    steps: list = []

    def emit(step: str) -> None:
        for name in _PROBE_LOGGERS:
            try:
                raise ValueError("boom sk-test-FAKE-log-probe-000000000000")
            except ValueError:
                logging.getLogger(name).warning("probe %s %s", step, "password=sk-test-FAKE-arg-00000000", exc_info=True)
        steps.append([step, logging.Logger.callHandlers is original])

    emit("before")
    with redaction():
        emit("outer")
        with redaction():
            emit("inner")
        emit("outer_again")
    emit("after")
    return steps


def function_payload(spec: dict) -> dict:
    """検査の関数 1 つを外の世界の中で呼んだ結果（例外は型の名前で残す）。`calls` があれば引数の組ごとに順に呼ぶ。"""
    dc = doctor()
    with world(spec.get("world", {})) as w:
        fn = getattr(dc, spec["fn"])
        if spec.get("log_probe"):
            value: dict = {"steps": _log_probe(fn)}
        elif "calls" in spec:
            value = {"calls": [_call(fn, list(c), {}, dc) for c in spec["calls"]]}
        else:
            value = _call(fn, spec.get("args", []), spec.get("kwargs", {}), dc)
        value.update(events=list(w.events), logs=list(w.logs))
    return value


# ---- ケースの一覧・期待値 ----

def _cases():
    import _doctor_golden_cases as cases
    return cases


def run_all_cases() -> list[str]:
    return list(_cases().RUN_ALL)


def function_cases() -> list[str]:
    return list(_cases().FUNCTIONS)


def case_payload(name: str) -> dict:
    from sherpa import app_version
    app_version.current()   # 版の計算（git の呼び出し）はプロセスで 1 回だけ。どのケースの記録にも入れない
    cases = _cases()
    if name in cases.RUN_ALL:
        return run_all_payload(cases.RUN_ALL[name])
    return function_payload(cases.FUNCTIONS[name])


def golden_path(name: str) -> Path:
    return RUN_ALL_GOLDEN if name in _cases().RUN_ALL else FUNCTIONS_GOLDEN


def read_golden(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _compact(value: Any, depth: int = 0) -> str:
    """ケース → 鍵 → 列の 1 要素を 1 行にした JSON（差分を行で読める・ファイルを膨らませない）。"""
    pad = " " * (depth + 1)
    if isinstance(value, dict) and depth < 2 and value:
        body = ",\n".join(f"{pad}{json.dumps(k, ensure_ascii=False)}: {_compact(v, depth + 1)}" for k, v in value.items())
        return "{\n" + body + "\n" + " " * depth + "}"
    if isinstance(value, list) and depth == 2 and value:
        body = ",\n".join(pad + json.dumps(v, ensure_ascii=False) for v in value)
        return "[\n" + body + "\n" + " " * depth + "]"
    return json.dumps(value, ensure_ascii=False)


def write_golden(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_compact(data) + "\n", encoding="utf-8")


def diff_lines(old: Any, new: Any, name: str) -> list[str]:
    a = json.dumps(old, ensure_ascii=False, indent=1).splitlines()
    b = json.dumps(new, ensure_ascii=False, indent=1).splitlines()
    return [line.rstrip("\n") for line in difflib.unified_diff(a, b, f"old/{name}", f"new/{name}", n=2, lineterm="")]


def import_check(repo: Path) -> None:
    """`repo` の sherpa と scripts.doctor_parts が読まれていることを確かめる（比べる側の木の取り違えを防ぐ）。"""
    import sherpa
    for mod in (sherpa, importlib.import_module("scripts.doctor_parts")):
        if not Path(mod.__file__).resolve().is_relative_to(repo.resolve()):
            raise SystemExit(f"{mod.__name__} が {repo} から読まれていません: {mod.__file__}")

