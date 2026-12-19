"""起動時の処理（`sherpa/api.py` の `_seed_*`・`_warn_*`・掃除）の出力を固定する補助（部品へ分ける前後で出力が変わらないことの網）。

試験（test_startup_golden.py）と期待値の作り直し・比べ（scripts/golden/startup_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- ケース（`_startup_golden_cases*`）: 環境変数・一時フォルダの利用者領域・偽の DB の応答を決め、`sherpa.api` の関数を順に呼ぶ。
- 差し替えるのは外部境界だけ: Postgres（`psycopg.connect` と接続の溜まり）・時計（`time.time`・`time.monotonic`）・
  乱数（`secrets.token_bytes`）・スレッドの起動の記録（`threading.Thread.start`）・環境変数・利用者領域の置き場（`_USERS_DIR`）。
  外部境界では通らない失敗の分岐だけ、`faults` で依存先の関数を失敗させる。
- 持つ値: 呼び出しごとの戻り値・例外・DB への文と引数の順・起動したスレッド・`sherpa` のログ（レベルと全文）・
  利用者領域の前後の一覧・ケースの後のプロセスの状態（認証の起動の印・OpenAI 接続先の止め）。
"""
from __future__ import annotations

import atexit
import datetime as _dt
import difflib
import importlib
import json
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "startup"
NOW = 1_700_000_000.0
CREATED_AT = _dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=_dt.timezone.utc)
DAY = 86400

# 守ること: ケースの中ではこの接頭辞の環境変数を全部外し、ケースが決めた値だけを置く。
_ENV_PREFIXES = ("SHERPA_", "OPENAI_", "AZURE_", "OLLAMA_", "CODEX_", "ES_", "NEO4J_", "PG", "DATABASE_URL",
                 "GEMINI_", "POSTGRES_", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_CASE_MODULES = ("_startup_golden_cases", "_startup_golden_cases_seed", "_startup_golden_cases_maint")


def api():
    return importlib.import_module("sherpa.api")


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
        self.subs = [(str(base), "<BASE>"), (str(ROOT), "<REPO>")]

    def text(self, s: str) -> str:
        for old, new in self.subs:
            s = s.replace(old, new)
        return s

    def __call__(self, value: Any) -> Any:
        from psycopg.types.json import Json
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Path):
            return "path:" + self.text(str(value))
        if isinstance(value, Json):
            return {"$json": self(value.obj)}
        if isinstance(value, _dt.datetime):
            return "dt:" + value.isoformat()
        if isinstance(value, threading.Thread):
            return f"<Thread {value.name} daemon={value.daemon}>"
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        if isinstance(value, (set, frozenset)):
            return sorted((self(v) for v in value), key=lambda v: json.dumps(v, ensure_ascii=False))
        if isinstance(value, dict):
            return {str(k): self(v) for k, v in value.items()}
        if value is None or isinstance(value, (int, float, bool)):
            return value
        return f"<{type(value).__name__}>"


class _Patches:
    """属性の差し替えと戻し。戻すときは読んだ値を書き戻す（入口の名前でも置き場所の名前を消さない）。"""

    def __init__(self):
        self._undo: list[Callable[[], None]] = []

    def set(self, obj: Any, name: str, value: Any) -> None:
        old = getattr(obj, name)
        setattr(obj, name, value)
        self._undo.append(lambda: setattr(obj, name, old))

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


def _sql_text(sql: Any) -> str:
    return " ".join(str(sql).split())


class _Cursor:
    def __init__(self, rows: list):
        self._rows = [dict(r) for r in rows]
        self.rowcount = len(self._rows)

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        out, self._rows = self._rows, []
        return out


def _db_error(kind: str) -> BaseException:
    import psycopg
    if kind == "lock":
        return psycopg.errors.LockNotAvailable("lock not available (fake)")
    return psycopg.OperationalError("database unavailable (fake)")


def audit_row(sql: str, params: tuple) -> list:
    """`INSERT INTO audit_log ... RETURNING` の応答（引数をそのまま返し、id と作成時刻だけ足す）。"""
    names = ("actor_user_id", "action", "resource_type", "resource_id", "detail", "outcome", "reason", "severity",
             "request_id", "session_id", "ip_hash", "user_agent", "before_state", "after_state")
    row = {"id": 41}
    for k, v in zip(names, params):
        row[k] = getattr(v, "obj", v)
    row["created_at"] = CREATED_AT
    return [row]


# 監査の 1 行の書き込み（チェーンの先頭は空）。ケースの規則の後ろに必ず足す。
AUDIT_RULES = [["SELECT last_hash, cnt FROM audit_chain_head", []], ["INSERT INTO audit_log", audit_row]]


class FakeDb:
    """偽の Postgres。`db` の指定（`"down"` か規則の列 `[部分文字列（&& で且つ）, 応答]`）から応答を返し、文と引数を記録する。
    応答は行の列・`{"raise": 種類}`・`{"seq": [応答, ...]}`（当たるたびに次へ・最後は繰り返す）・`(文, 引数) -> 行の列` の関数。"""

    def __init__(self, world: "World", spec: Any):
        self.w = world
        self.down = spec == "down"
        self.rules = ([] if self.down else list(spec or [])) + AUDIT_RULES
        self.hits: dict[int, int] = {}
        self.lock = threading.Lock()

    def connect(self, *a, **kw):
        shown = {k: (v.__name__ if callable(v) else v) for k, v in sorted(kw.items())}
        self.w.log("pg.connect", shown)
        if self.down:
            raise _db_error("down")
        return _Conn(self)

    def respond(self, sql: Any, params: Any) -> _Cursor:
        q = _sql_text(sql)
        with self.lock:
            self.w.log("sql", q, params)
            for i, (pattern, resp) in enumerate(self.rules):
                if all(part in q for part in pattern.split("&&")):
                    if isinstance(resp, dict) and "seq" in resp:
                        n = self.hits.get(i, 0)
                        self.hits[i] = n + 1
                        resp = resp["seq"][min(n, len(resp["seq"]) - 1)]
                    if callable(resp):
                        resp = resp(q, tuple(params or ()))
                    if isinstance(resp, dict) and "raise" in resp:
                        self.w.log("sql.raise", resp["raise"])
                        raise _db_error(resp["raise"])
                    base = str(self.w.base)
                    return _Cursor([{k: v.replace("$BASE", base) if isinstance(v, str) else v for k, v in r.items()}
                                    for r in resp])
        return _Cursor([])


class _Conn:
    def __init__(self, db: FakeDb):
        self.db = db

    def execute(self, sql, params=None, **kw):
        return self.db.respond(sql, params)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.db.w.log("pg.exit", "rollback" if exc_type else "commit")
        return False

    def commit(self):
        self.db.w.log("pg.commit")

    def rollback(self):
        self.db.w.log("pg.rollback")

    def close(self):
        self.db.w.log("pg.close")


class _Pool:
    """接続の溜まり（`sherpa.store.db._PG_POOL`）の偽物。"""

    def __init__(self, db: FakeDb):
        self.db = db

    def getconn(self, *a, **kw):
        self.db.w.log("pool.getconn")
        if self.db.down:
            raise _db_error("down")
        return _Conn(self.db)

    def putconn(self, conn):
        self.db.w.log("pool.putconn")

    def close(self, *a, **kw):
        return None


class FakeStop:
    """止める合図（`threading.Event`）の偽物。`wait` は `spins` 回だけ False を返し、その後は True（止まる）。"""

    def __init__(self, world: "World", is_set: bool = False, spins: int = 0):
        self.w, self._set, self.spins, self.waits = world, is_set, spins, 0

    def is_set(self) -> bool:
        self.w.log("stop.is_set", self._set)
        return self._set

    def wait(self, timeout=None) -> bool:
        self.waits += 1
        stopped = self.waits > self.spins
        self.w.log("stop.wait", timeout, stopped)
        return stopped


class _LogCapture(logging.Handler):
    def __init__(self, world: "World"):
        super().__init__(logging.DEBUG)
        self.w = world

    def emit(self, record: logging.LogRecord) -> None:
        self.w.logs.append([record.levelname, self.w.norm.text(record.getMessage())])


_SESSION_DIR: list[Path] = []


def _session_dir() -> Path:
    """このプロセスの一時フォルダ（ケースごとの利用者領域の親。終わるまで消さない）。"""
    if not _SESSION_DIR:
        d = Path(os.path.realpath(tempfile.mkdtemp(prefix="startup-golden-")))
        atexit.register(_rmtree_forced, d)
        _SESSION_DIR.append(d)
    return _SESSION_DIR[0]


def _rmtree_forced(d: Path) -> None:
    for dirpath, dirs, _names in os.walk(d):
        for nm in dirs:
            try:
                os.chmod(os.path.join(dirpath, nm), 0o755, follow_symlinks=False)
            except OSError:
                pass
    shutil.rmtree(d, ignore_errors=True)


class World:
    """1 ケースの外の世界。利用者領域・偽の DB を持ち、呼ばれた順に `events` へ記録する。"""

    def __init__(self, spec: dict):
        self.spec = spec
        n = len(list(_session_dir().iterdir()))
        self.base = _session_dir() / f"c{n}"
        self.users = self.base / "users"
        self.norm = _Norm(self.base)
        self.events: list = []
        self.logs: list = []
        self.threads: list[threading.Thread] = []
        self.db = FakeDb(self, spec.get("db"))

    def log(self, *event: Any) -> None:
        self.events.append(self.norm(list(event)))

    def path(self, rel: str) -> Path:
        return self.base / rel


def _materialize(w: World) -> None:
    """ケースのフォルダ（`dirs`）・ファイル（`files`）・symlink・更新時刻・権限を置く。"""
    w.base.mkdir(parents=True)
    for rel in w.spec.get("dirs") or []:
        w.path(rel).mkdir(parents=True, exist_ok=True)
    for rel, content in (w.spec.get("files") or {}).items():
        p = w.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    for rel, target in (w.spec.get("symlinks") or {}).items():
        p = w.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.symlink_to(target.replace("$BASE", str(w.base)))
    for rel, mtime in (w.spec.get("mtimes") or {}).items():
        os.utime(w.path(rel), (mtime, mtime), follow_symlinks=False)


def _chmod(w: World) -> None:
    for rel, mode in (w.spec.get("chmod") or {}).items():
        os.chmod(w.path(rel), mode)


def _unchmod(w: World) -> None:
    for rel in (w.spec.get("chmod") or {}):
        try:
            os.chmod(w.path(rel), 0o755)
        except OSError:
            pass


def _tree(w: World) -> list:
    """利用者領域の一覧（相対パス・種類）。"""
    out = []
    if not w.base.exists():
        return out
    for dirpath, dirs, names in os.walk(w.base):
        for nm in sorted(dirs + names):
            p = Path(dirpath) / nm
            rel = p.relative_to(w.base).as_posix()
            if p.is_symlink():
                out.append([rel, "link:" + w.norm.text(os.readlink(p))])
            elif p.is_dir():
                out.append([rel, "dir"])
            else:
                out.append([rel, "file:" + p.read_text(encoding="utf-8")])
        dirs[:] = sorted(d for d in dirs if not (Path(dirpath) / d).is_symlink())
    return sorted(out)


def _env(w: World) -> dict:
    env = {"SHERPA_PG_DSN": "host=pg-fake.test dbname=fake user=fake"}
    env.update(w.spec.get("env") or {})
    return {k: v.replace("$BASE", str(w.base)) for k, v in env.items() if v is not None}


def _install(w: World, p: _Patches) -> None:
    """外部境界の偽物を入れ、プロセスに残る状態を決まった値にする。"""
    import psycopg

    from sherpa import llm, reconcile, runtime_deps, store
    from sherpa.store import db as store_db
    from sherpa.store import settings as store_settings
    p.set(psycopg, "connect", w.db.connect)
    # 前の試験の後でも同じ状態から流す（スキーマは適用済み・接続の溜まりは偽物・設定の写しは空）
    p.set(store_db, "_inited", True)
    p.set(store_db, "_PG_POOL", _Pool(w.db))
    p.set(store_settings, "_system_settings_cache", None)
    p.set(store_settings, "_system_settings_cache_ts", 0.0)
    # 単体の試験の土台（conftest）が固定した設定の読み取りを、本物（偽の DB を読む）へ戻す
    p.set(store, "get_system_settings", store_settings.get_system_settings)
    p.set(store, "_read_system_settings_fresh", store_settings._read_system_settings_fresh)
    p.set(time, "time", lambda: NOW)
    p.set(time, "monotonic", lambda: 5000.0)
    p.set(secrets, "token_bytes", lambda n=32: bytes(range(n)))
    real_start = threading.Thread.start

    def start(thread, *a, **k):
        w.log("thread.start", thread.name, thread.daemon)
        w.threads.append(thread)
        return real_start(thread, *a, **k)

    p.set(threading.Thread, "start", start)
    real_iterdir = Path.iterdir
    # フォルダの中の並びはファイルシステムで違うので、名前の順にそろえる
    p.set(Path, "iterdir", lambda self: iter(sorted(real_iterdir(self))))
    p.set(runtime_deps, "_USERS_DIR", w.users)
    p.set(api(), "_USERS_DIR", w.users)
    p.set(api(), "_auth_startup_audited", bool(w.spec.get("audited")))
    p.set(reconcile, "_warned_test_db_isolated", False)
    p.set(llm, "_openai_endpoint_seed_blocked_reason", w.spec.get("blocked"))
    from sherpa.startup import env_seed
    p.set(env_seed, "_last_embed_switch_hold", False)
    for target, kind in (w.spec.get("faults") or {}).items():
        mod_name, attr = target.rsplit(".", 1)
        mod = importlib.import_module(mod_name)

        def _fail(*a, _t=target, _k=kind, **k):
            w.log("fault", _t)
            if _k == "valueerror":
                raise ValueError(f"fault injected ({_t})")
            raise RuntimeError(f"fault injected ({_t})")

        p.set(mod, attr, _fail)


def _arg(w: World, v: Any) -> Any:
    """呼び出しの引数の印（`{"$path": 相対}`・`{"$stop": {...}}`）を実物にする。"""
    if isinstance(v, dict) and len(v) == 1:
        (k, rel), = v.items()
        if k == "$path":
            return w.path(rel)
        if k == "$stop":
            return FakeStop(w, **rel)
    if isinstance(v, list):
        return [_arg(w, x) for x in v]
    return v


def _join(w: World) -> None:
    while w.threads:
        t = w.threads.pop(0)
        t.join(timeout=20)
        if t.is_alive():
            w.log("thread.alive", t.name)


def _call(w: World, call: dict) -> Any:
    a = api()
    if "get" in call:
        return getattr(a, call["get"])
    fn = getattr(a, call["fn"])
    return fn(*[_arg(w, x) for x in call.get("args") or []], **{k: _arg(w, v) for k, v in (call.get("kw") or {}).items()})


def _call_record(w: World, call: dict) -> dict:
    try:
        rec = {"ret": w.norm(_call(w, call))}
    except Exception as e:  # noqa: BLE001
        rec = {"raise": f"{type(e).__name__}: {w.norm.text(str(e))}"}
    _join(w)
    return rec


def case_run(spec: dict) -> dict:
    """1 ケースを流して記録を返す（差し替え・環境変数・権限は必ず元へ戻す）。"""
    from sherpa import llm
    w = World(spec)
    saved_env = dict(os.environ)
    saved_cwd = os.getcwd()
    p = _Patches()
    handler = _LogCapture(w)
    logger = logging.getLogger("sherpa")
    old_level = logger.level
    try:
        for k in list(os.environ):
            if k.startswith(_ENV_PREFIXES):
                del os.environ[k]
        _materialize(w)
        before = _tree(w)
        os.environ.update(_env(w))
        env_set = dict(os.environ)
        _install(w, p)
        _chmod(w)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        if spec.get("cwd"):
            os.chdir(w.path(spec["cwd"]))
        out = [_call_record(w, call) for call in spec["calls"]]
        _unchmod(w)
        state = {"auth_startup_audited": api()._auth_startup_audited,
                 "openai_endpoint_seed_blocked": w.norm(llm.openai_endpoint_seed_blocked_reason())}
        env_changed = sorted(k for k in set(env_set) | set(os.environ) if env_set.get(k) != os.environ.get(k))
    finally:
        os.chdir(saved_cwd)
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        _unchmod(w)
        p.undo()
        os.environ.clear()
        os.environ.update(saved_env)
    rec = {"calls": out, "events": w.events, "logs": w.logs, "state": state, "env_changed": env_changed}
    if spec.get("dirs") or spec.get("files") or spec.get("symlinks") or spec.get("tree"):
        rec["tree_before"] = before
        rec["tree_after"] = _tree(w)
    return rec


def case_payload(name: str) -> dict:
    return case_run(_spec(name))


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
    for mod in (sherpa, api()):
        if not Path(mod.__file__).resolve().is_relative_to(repo.resolve()):
            raise SystemExit(f"{mod.__name__} が {repo} から読まれていません: {mod.__file__}")
