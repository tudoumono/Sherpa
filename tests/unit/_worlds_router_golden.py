"""資料フォルダの管理のエンドポイント（`sherpa/routers/world_admin/`）の出力を固定する補助（部品へ分ける前後で出力が変わらないことの網）。

試験（test_worlds_router_golden.py）と期待値の作り直し・比べ（scripts/golden/worlds_router_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- ケース（`_worlds_router_golden_cases`）: 資料フォルダの行・取り込みの記録・依存先の応答を合成で決め、3 つのルーターを入れた
  FastAPI へ TestClient で要求を順に送る。ルートを持たない関数は入口の名前から直接呼ぶ。
- 差し替えるのは外部境界と依存先だけ: ログインと管理者の判定（入口の `_current_user`・`_require_admin`）・プレビューの組み立て
  （入口の `build_preview`・`build_preview_graph`）・資料フォルダの名前の解決と検証（入口の `_resolve_world`・`valid_world`。
  本物を呼んで呼ばれた順だけ記録する）・`sherpa.store` の読み書き（メモリの中の偽物）・背景の受付・資料フォルダの解決と
  差分・ディスクの見積もり・ファイルの状態・稼働状況と OCR・原本の場所・フォルダの集計・優先と除外の印・失敗の一覧・時計・
  Postgres への接続（呼ばれたら失敗させる）。このモジュール自身の関数は差し替えない。フォルダは一時フォルダの実物を使う。
- 持つ値: 応答の状態コード・本文の生の文字列（鍵の並びを見る）・Content-Type・依存先の呼ばれた順と引数・`sherpa` のログ・
  一時フォルダの前後の差・直接呼んだ関数の戻り値か例外。
"""
from __future__ import annotations

import ast
import contextlib
import copy
import difflib
import importlib
import inspect
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "worlds_router"
CASES_GOLDEN = GOLDEN_DIR / "cases.json"
ROUTES_CASE = "route_table"
CONSTS_CASE = "constants"

# 守ること: ケースの中ではこの接頭辞の環境変数を全部外し、ケースが決めた値だけを置く。
_ENV_PREFIXES = ("SHERPA_", "OPENAI_", "AZURE_", "OLLAMA_", "CODEX_", "ES_", "NEO4J_", "PG", "DATABASE_URL",
                 "GEMINI_", "AWS_", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_NOW_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00")
ADMIN = {"uid": "admin-a", "role": "admin"}
MEMBER = {"uid": "member-b", "role": "user"}
TMP = "<tmp>"

# 値を書き換えない定数（固定の値として持つ）。
CONST_NAMES = ("_GRAPH_UNAVAILABLE_MESSAGE", "_EXTRACT_LOCK_TIMEOUT_MS", "_INGEST_UNAVAILABLE_MESSAGE",
               "_STATUS_FLAGS_LIMIT", "_STAGE_LABELS", "_STEP_LABELS", "_NEW_WORLD_REGISTRY_KEY",
               "_ES_NOT_COARSE_REASONS", "_RUN_STATE_TTL_SEC", "_ES_PROGRESS_STAGE")


def part(name: str):
    """部品 `sherpa.routers.world_admin` の下位モジュール。"""
    return importlib.import_module(f"sherpa.routers.world_admin.{name}")


def home(name: str):
    """部品の最上位の名前 `name` を持つ下位モジュール（ちょうど 1 つ）。"""
    import pkgutil
    package = importlib.import_module("sherpa.routers.world_admin")
    found = [m for m in (part(i.name) for i in pkgutil.iter_modules(package.__path__)) if name in vars(m)]
    if len(found) != 1:
        raise KeyError(f"{name}: {[m.__name__ for m in found]}")
    return found[0]


def plain(value: Any) -> Any:
    """記録できる形へ（集合は並べ替え・鍵の並びは保つ・Path は文字列）。"""
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(plain(v) for v in value)
    if isinstance(value, dict):
        return [[str(k), plain(v)] for k, v in value.items()]
    if isinstance(value, Path):
        return "path:" + str(value)
    if type(value).__name__ == "HTTPException":
        return ["HTTPException", value.status_code, value.detail]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return f"<{type(value).__name__}>"


def source_literal(name: str) -> Any:
    """部品の名前の、置き場所のソースに書かれた値（試験の土台が差し替えていても書かれた値を返す）。"""
    module = home(name)
    tree = ast.parse(Path(inspect.getsourcefile(module)).read_text(encoding="utf-8"))
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            return ast.literal_eval(node.value)
    raise KeyError(name)


class _Patches:
    """属性の差し替えと戻し。戻すときは読んだ値を書き戻す（入口の転送を通っても置き場所の名前を消さない）。"""

    def __init__(self):
        self._undo: list[Callable[[], None]] = []

    def set(self, obj: Any, name: str, value: Any) -> None:
        old = getattr(obj, name)
        setattr(obj, name, value)
        self._undo.append(lambda: setattr(obj, name, old))

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


def _error(kind: str, name: str) -> BaseException:
    """偽物が投げる例外（`kind` の名前 → 例外）。"""
    import psycopg

    from sherpa import file_state, world_admin_service as was
    from sherpa.ingest import background
    msg = f"fault injected ({name})"
    if kind == "lock":
        return psycopg.errors.LockNotAvailable(msg)
    if kind == "conflict":
        return background.ConflictError("w-busy", "rebind", 77)
    if kind == "shutdown":
        return background.ShuttingDownError(msg)
    if kind.startswith("admin_"):
        cls = {"admin_validation": was.WorldAdminValidationError, "admin_notfound": was.WorldAdminNotFoundError,
               "admin_conflict": was.WorldAdminConflictError, "admin_unavailable": was.WorldAdminUnavailableError,
               "admin_other": was.WorldAdminError}[kind]
        return cls(f"資料フォルダの判定の失敗（{name}）")
    if kind.startswith("file_state:"):
        return file_state.FileStateError(int(kind.split(":")[1]), f"ファイルの状態の失敗（{name}）")
    if kind == "oserror":
        return OSError(5, msg)
    return RuntimeError(msg)


class World:
    """1 ケースの外の世界。`spec` の行と応答を返し、呼ばれた順に `events` へ記録する。"""

    def __init__(self, spec: dict, tmp: Path):
        self.spec = spec
        self.tmp = tmp
        self.events: list[list] = []
        self.answers: dict = {k: self.fill(v) for k, v in spec.get("answers", {}).items()}
        self.worlds: dict[str, dict] = {r["world_id"]: self.fill(dict(r)) for r in spec.get("worlds", [])}
        self.counts: dict[str, int] = {}
        self.clock = float(spec.get("clock", 1000.0))
        self.block: dict | None = None

    def fill(self, value: Any) -> Any:
        """spec の `<tmp>` を一時フォルダの実際の場所へ。"""
        if isinstance(value, str):
            return value.replace(TMP, str(self.tmp))
        if isinstance(value, list):
            return [self.fill(v) for v in value]
        if isinstance(value, dict):
            return {k: self.fill(v) for k, v in value.items()}
        return value

    def scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            return _NOW_RE.sub("<now>", value.replace(str(self.tmp), TMP))
        if isinstance(value, list):
            return [self.scrub(v) for v in value]
        return value

    def log(self, *event: Any) -> None:
        self.events.append(self.scrub(plain(list(event))))

    def answer(self, name: str, default: Any, *args) -> Any:
        """`answers[name]` の値（無ければ `default`）。`{"raise": 種類}` は失敗・`{"seq": [...]}` は呼ぶたびに次・
        `{"by": {第 1 引数: 値}, "else": 値}` は第 1 引数で選ぶ。"""
        n = self.counts.get(name, 0)
        self.counts[name] = n + 1
        value = self.answers.get(name, default)
        while isinstance(value, dict) and ({"seq"} == set(value) or "by" in value):
            if "seq" in value:
                value = value["seq"][min(n, len(value["seq"]) - 1)]
            else:
                value = value["by"].get(str(args[0]) if args else "", value.get("else"))
        if isinstance(value, dict) and set(value) == {"raise"}:
            raise _error(value["raise"], name)
        return copy.deepcopy(value)


def _store_fakes(w: World) -> dict[str, Callable]:
    """`sherpa.store` の読み書きの偽物（名前 → 関数）。"""

    def rec(name: str, value_fn: Callable):
        def _fn(*args, **kw):
            w.log("store." + name, list(args), kw)
            w.clock += w.spec.get("tick", {}).get(name, 0.0)
            return value_fn(name, *args, **kw)
        return _fn

    def row_of(name, wid, *a, **k):
        row = w.worlds.get(wid)
        return w.answer(name, copy.deepcopy(row) if row else None, wid)

    def by_root(name, root):
        hit = next((r for r in w.worlds.values() if r.get("root_path") == root), None)
        return w.answer(name, copy.deepcopy(hit) if hit else None, root)

    def plain_answer(default):
        return lambda name, *a, **k: w.answer(name, default, *a)

    def close_dead(name, wid):
        if w.block is not None and not w.block["entered"].is_set():
            w.block["entered"].set()
            w.block["release"].wait(5)
        return w.answer(name, None, wid)

    @contextlib.contextmanager
    def world_lock(wid, timeout_ms=None):
        w.log("store.world_lock", [wid], {"timeout_ms": timeout_ms})
        w.answer("world_lock", None, wid)
        try:
            yield
        finally:
            w.log("store.world_lock.exit", [wid])

    def set_rs(name, wid, value):
        ok = w.answer(name, True, wid)
        if ok and wid in w.worlds:
            w.worlds[wid]["resolve_settings"] = copy.deepcopy(value)
        return ok

    return {
        "get_world": rec("get_world", row_of),
        "get_world_status_row": rec("get_world_status_row", row_of),
        "list_worlds_db": rec("list_worlds_db", lambda name: w.answer(name, [copy.deepcopy(r) for r in w.worlds.values()])),
        "world_by_root": rec("world_by_root", by_root),
        "add_ingest_run": rec("add_ingest_run", plain_answer({"id": 1})),
        "close_dead_extracting": rec("close_dead_extracting", close_dead),
        "get_latest_run_status": rec("get_latest_run_status", plain_answer(None)),
        "get_latest_published_run_summary": rec("get_latest_published_run_summary", plain_answer(None)),
        "get_latest_es_run_summary": rec("get_latest_es_run_summary", plain_answer(None)),
        "get_latest_terminal_run_failure": rec("get_latest_terminal_run_failure", plain_answer(None)),
        "get_recent_es_attempts": rec("get_recent_es_attempts", plain_answer([])),
        "get_latest_completed_run_at": rec("get_latest_completed_run_at", plain_answer(None)),
        "unfinished_state": rec("unfinished_state", plain_answer(None)),
        "unfinished_docs": rec("unfinished_docs", plain_answer([])),
        "list_failed_docs": rec("list_failed_docs", plain_answer([])),
        "world_lock": world_lock,
        "set_scan_report_if_unchanged": rec("set_scan_report_if_unchanged", plain_answer(True)),
        "set_resolve_settings": rec("set_resolve_settings", set_rs),
        "audit": rec("audit", plain_answer(None)),
        "list_ingest_runs": rec("list_ingest_runs", plain_answer([])),
    }


class _Rules:
    def __init__(self, items):
        self.items = [SimpleNamespace(**i) for i in items]


def _deps_fakes(w: World) -> list[tuple[Any, str, Any]]:
    """`sherpa.store` 以外の外部境界と依存先の偽物（[モジュール, 名前, 値]）。"""
    import psycopg

    from sherpa import corpus_docs, disk_estimate, doc_ledger, file_state, path_rules, world_admin_service, worlds
    from sherpa.ingest import background, ocr_switch, ocr_engine, worker_status; from sherpa.ingest.derived import ocr_routes, publish
    from sherpa.ingest.runs import failed_list
    from sherpa.store import ocr_jobs, ocr_remaining

    def rec(name: str, default_fn: Callable):
        def _fn(*args, **kw):
            w.log(name, list(args), kw)
            return default_fn(*args, **kw)
        return _fn

    def ans(name: str, default: Any):
        return rec(name, lambda *a, **k: w.answer(name, default, *a))

    def world_dir(wid):
        value = w.answer("worlds.world_dir", str(w.tmp / "root"), wid)
        return Path(value) if value else None

    @contextlib.contextmanager
    def pin_world_root(wid, root):
        w.log("worlds.pin_world_root", [wid, root], {})
        yield

    def scan_report(wid):
        effect = w.spec.get("scan_effect")
        root = w.tmp / "root"
        if effect == "to_file":
            shutil.rmtree(root)
            root.write_text("x")
        elif effect == "swap":
            os.rename(root, w.tmp / "root_old")
            root.mkdir()
        elif effect == "remove":
            shutil.rmtree(root)
        return w.answer("corpus_docs.scan_report", _full_report(), wid)

    def original_path(rel, wid):
        value = w.answer("doc_ledger.original_path", str(w.tmp / "root" / rel), rel)
        return Path(value) if value else None

    def rules_for(wid):
        return _Rules(w.answer("path_rules.rules_for", [], wid))

    def submit(wid, op, fingerprint, payload=None, **kw):
        return tuple(w.answer("background.submit", [101, False], op))

    def pg_connect(*a, **k):
        w.log("psycopg.connect")
        raise RuntimeError("no database in this golden")

    return [
        (background, "submit", rec("background.submit", submit)),
        (world_admin_service, "resolve_root", rec("world_admin_service.resolve_root",
                                                  lambda path: w.answer("world_admin_service.resolve_root", path, path))),
        (world_admin_service, "generate_world_id", ans("world_admin_service.generate_world_id", "wgen")),
        (world_admin_service, "diff_path", ans("world_admin_service.diff_path", {
            "registered": False, "world_id": None, "label": None, "root_path": "/mnt/new", "added": ["a.txt"],
            "removed": [], "changed": [], "total": 1, "indexed": 0})),
        (world_admin_service, "ensure_registered", ans("world_admin_service.ensure_registered", {})),
        (disk_estimate, "request_estimate", ans("disk_estimate.request_estimate", {"state": "ready", "need_bytes": 5})),
        (disk_estimate, "log_start", ans("disk_estimate.log_start", None)),
        (file_state, "request", ans("file_state.request", {"state": "ready", "added": 1})),
        (worker_status, "snapshot", ans("worker_status.snapshot", {"ingest_message": None, "workers": 1})),
        (ocr_routes, "ocr_enabled", ans("office_md.ocr_enabled", True)),
        (publish, "is_conversion_target", ans("office_md.is_conversion_target", True)),
        (ocr_switch, "env_override", ans("ocr_switch.env_override", None)),
        (ocr_switch, "enabled", ans("ocr_switch.enabled", True)),
        (ocr_engine, "profile_hash", ans("ocr_worker.profile_hash", "profile-1")),
        (ocr_jobs, "worker_availability_summary", ans("ocr_jobs.worker_availability_summary", {"available": True})),
        (ocr_remaining, "summary", ans("ocr_remaining.summary", {
            "counted": True, "shown": True, "enabled": True, "scan_pages": 3, "embedded_images": 7, "counting": False,
            "workers": 2, "samples": 9, "min_samples": 5, "seconds_per_item": 4.0, "eta_seconds": 20.0})),
        (doc_ledger, "original_path", rec("doc_ledger.original_path", original_path)),
        (worlds, "discover_world_ids", ans("worlds.discover_world_ids", ["v1", "w2"])),
        (worlds, "world_label", ans("worlds.world_label", "表示名")),
        (worlds, "world_dir", rec("worlds.world_dir", world_dir)),
        (worlds, "archives_dir", rec("worlds.archives_dir", lambda wid: w.tmp / "archives")),
        (worlds, "pin_world_root", pin_world_root),
        (corpus_docs, "scan_report", rec("corpus_docs.scan_report", scan_report)),
        (path_rules, "rules_for", rec("path_rules.rules_for", rules_for)),
        (failed_list, "seed_failed_docs_once", ans("ingest_worker.seed_failed_docs_once", False)),
        (failed_list, "failed_files_from_table", ans("ingest_worker.failed_files_from_table", None)),
        (psycopg, "connect", pg_connect),
        (time, "monotonic", lambda: w.clock),
    ]


def _full_report() -> dict:
    from sherpa import corpus_docs
    return {**corpus_docs.empty_scan_report(), "scanned": 4, "indexed": 3, "office_failed": 1,
            "walk_skipped": {"symlink": 2, "unreadable_dir": 0, "outside_root": 1}}


class _LogTap(logging.Handler):
    def __init__(self, w: World):
        super().__init__(logging.DEBUG)
        self.w = w
        self.seen: list[list] = []

    def emit(self, record: logging.LogRecord) -> None:
        exc = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else None
        self.seen.append(self.w.scrub([record.name, record.levelname, record.getMessage(), exc]))


def _tree(root: Path) -> list[str]:
    out = []
    for p in sorted(root.rglob("*")):
        kind = "link" if p.is_symlink() else "dir" if p.is_dir() else "file"
        out.append(f"{kind}:{p.relative_to(root).as_posix()}")
    return out


def _build_fs(tmp: Path, spec: dict) -> None:
    """一時フォルダに spec の `fs`（`"dir:a/b"`・`"file:a/x.txt"`・`"link:a/l->b"`・`"locked:a/c"`）を作る。"""
    for item in ["dir:root", "dir:browse", *spec.get("fs", [])]:
        kind, _, rel = item.partition(":")
        if kind == "link":
            rel, _, target = rel.partition("->")
            (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(tmp / target, tmp / rel)
        elif kind == "file":
            (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp / rel).write_text("x")
        else:
            (tmp / rel).mkdir(parents=True, exist_ok=True)
            if kind == "locked":
                os.chmod(tmp / rel, 0)


def _unlock(tmp: Path) -> None:
    for p in tmp.rglob("*"):
        if p.is_dir() and not p.is_symlink():
            with contextlib.suppress(OSError):
                os.chmod(p, 0o755)
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o755)


@contextlib.contextmanager
def world(spec: dict):
    """`spec` の外の世界を組み、終わったら差し替え・環境変数・作り置き・一時フォルダを全部戻す。"""
    from fastapi import HTTPException

    from sherpa import store

    base, summary = part("base"), part("run_summary")
    tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="worlds-router-golden-")))
    _build_fs(tmp, spec)
    w = World(spec, tmp)
    patches = _Patches()
    saved_env = dict(os.environ)
    for name in [n for n in os.environ if n.startswith(_ENV_PREFIXES)]:
        del os.environ[name]
    os.environ.update(w.fill(spec.get("env", {"SHERPA_BROWSE_ROOTS": f"{TMP}/browse"})))
    logger = logging.getLogger("sherpa")
    tap, saved_level = _LogTap(w), logger.level
    logger.addHandler(tap)
    logger.setLevel(logging.DEBUG)
    w.logs = tap.seen
    user = spec.get("user", ADMIN)
    saved_cache, saved_locks = dict(summary._run_state_cache), dict(summary._run_state_locks)

    def current_user(request, **kw):
        w.log("current_user", user if isinstance(user, str) else user["uid"])
        if user == "401":
            raise HTTPException(401, "ログインが必要です")
        return dict(user)

    def require_admin(u):
        w.log("require_admin", u.get("role"))
        if u.get("role") != "admin":
            raise HTTPException(403, "管理者権限が必要です")
        return u

    def preview(name):
        def _fn(wid):
            w.log(name, [wid], {})
            return w.answer(name, {"world": wid, "docs": [{"rel": "a.md"}], "runs": 2}, wid)
        return _fn

    def spy(name, real):
        def _fn(*args, **kw):
            w.log(name, list(args), kw)
            return real(*args, **kw)
        return _fn

    try:
        summary._run_state_cache.clear()
        summary._run_state_locks.clear()
        patches.set(base, "_current_user", current_user)
        patches.set(base, "_require_admin", require_admin)
        patches.set(base, "build_preview", preview("build_preview"))
        patches.set(base, "build_preview_graph", preview("build_preview_graph"))
        patches.set(base, "_resolve_world", spy("resolve_world", base._resolve_world))
        patches.set(base, "valid_world", spy("valid_world", base.valid_world))
        patches.set(summary, "_RUN_STATE_TTL_SEC", spec.get("ttl", source_literal("_RUN_STATE_TTL_SEC")))
        for name, fn in _store_fakes(w).items():
            patches.set(store, name, fn)
        for obj, name, value in _deps_fakes(w):
            patches.set(obj, name, value)
        w.fs_before = _tree(tmp)
        yield w
    finally:
        patches.undo()
        summary._run_state_cache.clear()
        summary._run_state_cache.update(saved_cache)
        summary._run_state_locks.clear()
        summary._run_state_locks.update(saved_locks)
        logger.removeHandler(tap)
        logger.setLevel(saved_level)
        os.environ.clear()
        os.environ.update(saved_env)
        _unlock(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    base = part("base")
    app = FastAPI()
    app.include_router(base.ingest_preview_router)
    app.include_router(base.worlds_router)
    app.include_router(base.ingest_runs_router)
    return TestClient(app, raise_server_exceptions=False)


def _arg(w: World, value: Any) -> Any:
    """直接呼ぶ関数の引数の印（`{"path": …}`＝Path・`{"fn": 振る舞い}`＝呼ぶと振る舞う関数・`{"exc": 種類}`＝例外）。"""
    from fastapi import HTTPException
    if isinstance(value, dict) and set(value) == {"path"}:
        return Path(w.fill(value["path"]))
    if isinstance(value, dict) and set(value) == {"exc"}:
        return _error(value["exc"], "arg")
    if isinstance(value, dict) and set(value) == {"fn"}:
        kind = value["fn"]

        def _fn():
            w.log("fn", kind)
            if kind == "return":
                return {"ran": True}
            if kind == "http409":
                raise HTTPException(409, "衝突")
            if kind == "recorded":
                e = RuntimeError("already recorded")
                e._sherpa_ingest_run_recorded = True
                raise e
            raise _error(kind, "fn")
        return _fn
    return w.fill(value)


def _outcome(w: World, fn: Callable, args: list, kwargs: dict) -> dict:
    from fastapi import HTTPException
    try:
        return {"return": w.scrub(plain(fn(*[_arg(w, a) for a in args], **{k: _arg(w, v) for k, v in kwargs.items()})))}
    except HTTPException as e:
        cause = type(e.__cause__).__name__ if e.__cause__ else None
        return {"raise": ["HTTPException", e.status_code, w.scrub(str(e.detail)), cause]}
    except Exception as e:
        return {"raise": [type(e).__name__, w.scrub(str(e))]}


def _concurrent(w: World, wid: str) -> list:
    """同じ資料フォルダの `_run_state_cached` を 2 本同時に呼ぶ（1 本目が DB を読んでいる間に 2 本目が来る）。"""
    summary = part("run_summary")
    w.block = {"entered": threading.Event(), "release": threading.Event()}
    results: dict[str, Any] = {}

    def run(tag):
        results[tag] = plain(summary._run_state_cached(wid))

    first = threading.Thread(target=run, args=("first",))
    first.start()
    w.block["entered"].wait(5)
    second = threading.Thread(target=run, args=("second",))
    second.start()
    time.sleep(0.1)
    w.block["release"].set()
    first.join(5)
    second.join(5)
    w.block = None
    return [results.get("first") == results.get("second"), results.get("first") is not None]


def case_run(spec: dict) -> dict:
    """ケースの要求・呼び出しを順に流した結果（応答ごとの状態コード・Content-Type・本文・呼ばれた順・ログ・フォルダの差）。"""
    summary = part("run_summary")
    client = _client()
    out: list = []
    with world(spec) as w:
        for step in spec.get("steps", []):
            op = step[0]
            if op == "clock":
                w.clock = float(step[1])
                continue
            if op == "cache":
                out.append(["cache", sorted([k, v[0], (v[1] or {}).get("last_run_id")]
                                            for k, v in summary._run_state_cache.items()),
                            sorted(summary._run_state_locks)])
                continue
            if op == "concurrent":
                w.log("concurrent", step[1])
                out.append(["concurrent", _concurrent(w, step[1])])
                continue
            if op == "call":
                name, args, kwargs = step[1], step[2] if len(step) > 2 else [], step[3] if len(step) > 3 else {}
                w.log("call", name)
                out.append(["call", name, _outcome(w, getattr(home(name), name), args, kwargs)])
                continue
            method, path, *rest = step
            body = w.fill(rest[0]) if rest else None
            w.log("request", method, path)
            r = client.request(method, w.fill(path), **({"json": body} if body is not None else {}))
            out.append([r.status_code, r.headers.get("content-type"), w.scrub(r.text)])
        events, logs = list(w.events), list(w.logs)
        fs_after = _tree(w.tmp)
        fs = [sorted(set(w.fs_before) - set(fs_after)), sorted(set(fs_after) - set(w.fs_before))]
    return {"steps": out, "events": events, "logs": logs, "fs": fs}


def route_table() -> list:
    """3 つのルーターのルートの並び（ルーター・メソッド・パス・名前・タグ・応答の型・状態コード・引数）。"""
    base = part("base")
    out = []
    for label in ("ingest_preview_router", "worlds_router", "ingest_runs_router"):
        for route in getattr(base, label).routes:
            model = getattr(route, "response_model", None)
            d = route.dependant
            out.append([label, sorted(route.methods), route.path, route.name, list(route.tags),
                        getattr(model, "__name__", None), route.status_code,
                        [p.name for p in d.path_params], [[p.name, str(p.field_info.metadata)] for p in d.query_params],
                        [p.name for p in d.body_params], len(d.dependencies)])
    return out


def constants() -> list:
    """書かれた値のまま使う定数（置き場所の値と、置き場所のソースに書かれた値）。"""
    return [[name, plain(getattr(home(name), name)) if name != "_RUN_STATE_TTL_SEC" else None, plain(source_literal(name))]
            for name in CONST_NAMES]


# ---- ケースの一覧・期待値 ----

def _cases() -> dict:
    import _worlds_router_golden_cases as cases
    return cases.CASES


def all_cases() -> list[str]:
    return [ROUTES_CASE, CONSTS_CASE, *_cases()]


def case_payload(name: str) -> Any:
    if name == ROUTES_CASE:
        return {"routes": route_table()}
    if name == CONSTS_CASE:
        return {"constants": constants()}
    return case_run(_cases()[name])


def read_golden(path: Path = CASES_GOLDEN) -> dict:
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


def write_golden(data: dict, path: Path = CASES_GOLDEN) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_compact(data) + "\n", encoding="utf-8")


def diff_lines(old: Any, new: Any, name: str) -> list[str]:
    a = json.dumps(old, ensure_ascii=False, indent=1).splitlines()
    b = json.dumps(new, ensure_ascii=False, indent=1).splitlines()
    return [line.rstrip("\n") for line in difflib.unified_diff(a, b, f"old/{name}", f"new/{name}", n=2, lineterm="")]


def import_check(repo: Path) -> None:
    """`repo` の sherpa が読まれていることを確かめる（比べる側の木の取り違えを防ぐ）。"""
    import sherpa
    for mod in (sherpa, part("base")):
        if not Path(mod.__file__).resolve().is_relative_to(repo.resolve()):
            raise SystemExit(f"{mod.__name__} が {repo} から読まれていません: {mod.__file__}")
