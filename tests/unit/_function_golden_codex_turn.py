"""回答の実行の流れ（`CodexProvider.run` から `prepare_run`・`_attempt`・`_continue_until_done`・`close_session`・`assemble_result`）の出力の固定の土台。

境界だけを差し替える: codex のコマンド（偽のスクリプトを本物のサブプロセスで動かす・`_function_golden_codex_fake.py`）・DB（個人ファイルの記録と鍵・
会話の持ち主・設定）・出典を作る関数・スライドに変える実行ファイル・`uuid.uuid4`・環境変数。本体の関数は差し替えない（停止の関数と `wait` は包んで記録するだけ）。
1 ケースは 1 つ以上のターンで、ターンごとにイベントの列・起動の記録・ログ・DB と出典の呼び出し・停止の呼び出し・ターン後のファイルの木を持つ。
乱数で決まる名前・一時フォルダ・資料の置き場・経過秒・プロセス番号はならしてから持つ。大きい中身（設定・指示のファイル・プロンプト）は SHA-256 と長さにする。
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import tomllib
import types
import uuid
from pathlib import Path

import _function_golden_codex_fake as fake
import _mcp_window_fake

_MISSING = object()
_DROP_LOG_FUNCS = {"_kill_session_fallback_killpg"}  # OS で出方が違う縮退の警告は持たない
_KEEP_MCP_ENV = ("SHERPA_MCP_TOOLSET", "SHERPA_MCP_LEDGER_REQUIRED_EXTRA", "SHERPA_MCP_CONVERSATION_ID",
                 "SHERPA_MCP_TURN_ID", "SHERPA_MCP_LAYER", "SHERPA_MCP_SCOPE", "SHERPA_MCP_ASK_DISABLED",
                 "SHERPA_MCP_COVERAGE_NO_QUERY", "SHERPA_MCP_LEDGER_REQUIRE_REVIEW",
                 "SHERPA_MCP_LEDGER_REQUIRE_CONTINUATION_RESOLVED")
_TIME_MCP_ENV = ("SHERPA_MCP_RESEARCH_DEADLINE",)  # 壁時計の時刻（値は持たず、あることだけを持つ）
_PATH_MCP_ENV = ("SHERPA_MCP_LEDGER_DIR", "SHERPA_MCP_TMP_DIR", "SHERPA_MCP_SIDECAR", "SHERPA_MCP_CALL_LOG_DIR",
                 "SHERPA_MCP_PERSONAL_INDEX", "SHERPA_MCP_PERSONAL_DIR")
SOURCE_URL = "/dl/"
# 開発用の資料フォルダ（v1）でよく出るフォルダの短い名前。
_DOC_ALIASES = (("4期/03_開発/01_ソース/", "<src>/"), ("4期/02_設計/01_基本設計/", "<spec>/"))


def mods():
    """本体のモジュールを名前で引く（ここで import 文を書かない）。"""
    names = ("sherpa.agents", "sherpa.store", "sherpa.metering", "sherpa.proxy_bypass", "sherpa.agentic_search",
             "sherpa.providers.base", "sherpa.providers.codex.provider", "sherpa.providers.codex.codex_attempt",
             "sherpa.providers.codex.process", "sherpa.providers.codex.turn_state", "sherpa.providers.codex.turn_finish",
             "sherpa.providers.codex.turn_loop", "sherpa.providers.codex.turn_prepare", "sherpa.providers.codex.plan_ledger",
             "sherpa.providers.codex.sandbox")
    return types.SimpleNamespace(**{n.rsplit(".", 1)[-1]: importlib.import_module(n) for n in names})


class Patch:
    """属性の差し替えを積み、逆順に戻す。"""

    def __init__(self):
        self._undo: list = []

    def attr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name, _MISSING)))
        setattr(obj, name, value)

    def undo(self):
        while self._undo:
            obj, name, old = self._undo.pop()
            if old is _MISSING:
                delattr(obj, name)
            else:
                setattr(obj, name, old)


@contextlib.contextmanager
def clean_environ(values: dict):
    """環境変数を `values` だけにする。抜けるときに元へ戻す。"""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(values)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


class Recorder:
    """ターン中の境界の呼び出し（DB・出典・停止）とログを、ターンを動かすスレッドの分だけ順に溜める。"""

    def __init__(self):
        self.main = threading.get_ident()
        self.reset()

    def reset(self):
        self.db: list = []
        self.sources: list = []
        self.proc: list = []
        self.logs: list = []
        self.db_forbidden = 0

    def mine(self) -> bool:
        return threading.get_ident() == self.main


class _LogHandler(logging.Handler):
    def __init__(self, rec: Recorder):
        super().__init__(level=logging.INFO)
        self.rec = rec

    def emit(self, record):
        if record.thread == self.rec.main and record.funcName not in _DROP_LOG_FUNCS:
            self.rec.logs.append([record.name, record.levelname, record.getMessage()])


@contextlib.contextmanager
def capture_logs(rec: Recorder):
    logger = logging.getLogger("sherpa")
    saved = logger.level
    handler = _LogHandler(rec)
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved)


def _rec_popen(rec: Recorder, opts: dict, spawned: list):
    """`codex_attempt` が引く `subprocess.Popen` の代わり（起動と `wait` を記録する・`wait_timeout` なら時間切れにする）。"""
    class RecPopen(subprocess.Popen):
        def __init__(self, *a, **kw):
            if rec.mine():
                rec.proc.append("popen")
            super().__init__(*a, **kw)
            spawned.append(self)

        def wait(self, timeout=None):
            if rec.mine():
                rec.proc.append(f"wait {timeout}")
                if opts.get("wait_timeout"):
                    raise subprocess.TimeoutExpired(self.args, timeout)
            return super().wait(timeout)
    return RecPopen


def _wrap_proc(p: Patch, m, rec: Recorder, opts: dict, spawned: list) -> None:
    """停止の関数（プロセスグループ・セッション）と `Popen` を包む（中身は本物のまま）。"""
    real_killpg, real_ks = m.codex_attempt._killpg, m.process._kill_session

    def killpg(proc):
        if rec.mine():
            rec.proc.append("killpg")
        return real_killpg(proc)

    def kill_session(sid):
        if rec.mine():
            rec.proc.append("kill_session")
        return real_ks(sid)

    p.attr(m.codex_attempt, "_killpg", killpg)
    p.attr(m.process, "_kill_session", kill_session)
    ns = types.SimpleNamespace(**{k: getattr(subprocess, k) for k in dir(subprocess) if not k.startswith("__")})
    ns.Popen = _rec_popen(rec, opts, spawned)
    p.attr(m.codex_attempt, "subprocess", ns)


def _fake_store(p: Patch, m, rec: Recorder, opts: dict) -> None:
    """DB の境界（個人ファイルの鍵・記録・会話の持ち主・設定）を記録する偽物にする。DB への接続は数えて断る。"""
    store = m.store
    rows: list = []

    @contextlib.contextmanager
    def lock(uid, rel):
        rec.db.append(["lock", uid, rel])
        yield

    def no_live(uid, rel):
        ok = rel not in opts.get("live_names", ())
        rec.db.append(["no_live_upload", uid, rel, ok])
        return ok

    def record(uid, rel, path, size, sha, expires_at=None, *, origin):
        assert origin == "ai"
        days = None if expires_at is None else round((expires_at.timestamp() - _now()) / 86400)
        rec.db.append(["record", uid, rel, path, size, sha[:16], days])
        if opts.get("record_fails"):
            raise RuntimeError("偽の DB: 記録に失敗")
        rows.append(rel)
        return {"id": 100 + len(rows), "rel_path": rel}

    def owns(uid, cid):
        rec.db.append(["owns_conversation", uid, cid])
        if opts.get("owns") == "raise":
            raise RuntimeError("偽の DB: 届かない")
        return opts.get("owns", True)

    def live_rels(uid):
        rec.db.append(["live_workspace_rel_paths", uid])
        if opts.get("personal_files") == "raise":
            raise RuntimeError("偽の DB: 一覧を読めない")
        return list(opts.get("personal_files", ()))

    def forbid(*a, **kw):
        rec.db_forbidden += 1
        raise RuntimeError("golden: DB には繋がない")

    for name, fn in (("workspace_file_lock", lock), ("no_live_upload_for_path", no_live),
                     ("record_workspace_file", record), ("owns_conversation", owns),
                     ("live_workspace_rel_paths", live_rels), ("get_system_settings", lambda **kw: {}),
                     ("_read_system_settings_fresh", lambda **kw: {}), ("get_settings", lambda *a, **kw: {}),
                     ("world_swap_lock_shared", lambda *a, **kw: contextlib.nullcontext()),
                     ("list_document_names", lambda *a, **kw: []), ("read_ledger_for_listing", lambda *a, **kw: None),
                     ("get_world_root", lambda *a, **kw: None)):
        p.attr(store, name, fn)
    path_rules = importlib.import_module("sherpa.path_rules")
    p.attr(path_rules, "_fail_until", 0.0)
    p.attr(path_rules, "_last_good", None)
    import psycopg
    p.attr(psycopg, "connect", forbid)


def _fake_mcp_window(p: Patch, rec: Recorder, tmp: Path) -> None:
    """道具のサーバー（HTTP の窓口）と鍵の台帳の境界を、記録つきの共通の偽物にする（窓口は応答し、鍵の文脈は控えのファイルへ）。
    鍵の文脈は全体を記録に残し、出力にするとき（`compact_db_row`）に、ならしてから `_env_digest` の形にする。"""
    _mcp_window_fake.install(p.attr, tmp / ".mcp_keys", lambda row: rec.db.append(row))  # 守ること: rec.db はターンごとに作り直される


def _now() -> float:
    import time
    return time.time()


def make_sources_fake(rec: Recorder, mode: str | None):
    """出典を作る関数の偽物（呼ばれた資料の並びを記録・`raise1`／`raise2` は n 回目で例外）。"""
    if mode is None:
        return None

    def make(ids):
        rec.sources.append(list(ids))
        if mode == f"raise{len(rec.sources)}":
            raise RuntimeError("偽の出典: 作れない")
        return [{"doc_id": d, "download_url": SOURCE_URL + d} for d in ids]
    return make


_MARP = r'''
import pathlib, sys
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
if "__MODE__" == "fail":
    sys.exit(3)
out.write_text("<html>" + pathlib.Path(args[0]).name + "</html>", encoding="utf-8")
'''


def _marp(tmp: Path, mode: str | None):
    if mode is None:
        return lambda: None
    exe = tmp / "bin" / "marp"
    exe.write_text(f"#!{sys.executable} -IS\n" + _MARP.replace("__MODE__", mode), encoding="utf-8")
    exe.chmod(0o755)
    return lambda: str(exe)


def _fake_venv(tmp: Path) -> Path:
    """秘匿の列挙が歩く解釈系の置き場の代わり（小さく決まった中身）。"""
    venv = tmp / "venv"
    (venv / "lib").mkdir(parents=True, exist_ok=True)
    (venv / "lib" / "site.py").write_text("x = 1\n", encoding="utf-8")
    (venv / ".env").write_text("NAME=fake\n", encoding="utf-8")
    return venv


def _style(rec: Recorder, name: str):
    """調査の方式を決める関数の代わり（受け取った引数を記録し、ケースの方式を返す）。"""
    def effective_style(*args, **kw):
        rec.db.append(["effective_style", list(args), kw])
        return name
    return effective_style


def _uuid_counter():
    n = {"i": 0}

    def uuid4():
        n["i"] += 1
        return uuid.UUID(int=n["i"])
    return types.SimpleNamespace(uuid4=uuid4)


def base_environ(tmp: Path, bin_dir: Path, opts: dict) -> dict:
    """ターンを動かす間の環境変数（これ以外は持ち込まない）。"""
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env = {"PATH": fake.env_path(bin_dir), "HOME": str(home), "LANG": "C.UTF-8", "TMPDIR": str(tmp),
           "SHERPA_USE_FIXTURES": "1", "SHERPA_AUTH_DISABLED": "1", "SHERPA_USERS_DIR": str(tmp / "users"),
           "CODEX_HOME": "/nonexistent/sherpa-test-codex-home", "SHERPA_POWERSHELL_BIN": "/nonexistent/sherpa-no-powershell",
           "SHERPA_MD_WORKERS": "1", "SHERPA_CODEX_OUTPUT_SCHEMA": str(opts.get("schema", 2))}
    if opts.get("schema", 2) is None:
        del env["SHERPA_CODEX_OUTPUT_SCHEMA"]
    if opts.get("sandbox") is not None:
        env["SHERPA_CODEX_SANDBOX"] = opts["sandbox"]
    env.update({k: v.replace("{tmp}", str(tmp)) for k, v in (opts.get("env") or {}).items()})
    return env


@contextlib.contextmanager
def boundaries(tmp: Path, bin_dir: Path, rec: Recorder, opts: dict, spawned: list):
    """1 ケースの間、境界を差し替える（抜けるときに全部戻す）。"""
    m = mods()
    p = Patch()
    try:
        _fake_store(p, m, rec, opts)
        _fake_mcp_window(p, rec, tmp)
        p.attr(m.metering, "record", lambda *a, **kw: None)
        p.attr(m.plan_ledger, "effective_style", _style(rec, opts.get("style", "json")))
        p.attr(m.turn_state, "uuid", _uuid_counter())
        p.attr(m.turn_finish, "_marp_bin", _marp(tmp, opts.get("marp")))
        p.attr(m.turn_finish, "_detect_chrome_path", lambda: None)
        p.attr(m.sandbox, "_detect_chrome_path", lambda: None)
        te = m.sandbox.tool_env
        p.attr(te, "system_bin", lambda name: None)
        p.attr(te, "_MODULES", tmp / "no-modules")
        p.attr(te, "_NODE", tmp / "no-node")
        p.attr(te, "managed_codex", lambda: None)
        p.attr(te.ToolEnv, "_python_package", lambda self: (False, None))
        p.attr(te.ToolEnv, "read_roots", lambda self: [])
        p.attr(m.turn_prepare, "_venv_root", lambda: _fake_venv(tmp))
        p.attr(m.sandbox, "_venv_root", lambda: Path(sys.prefix).resolve())
        p.attr(m.agentic_search, "_tools_availability_cache", {"at": 0.0, "data": None})
        m.base._scope_kinds_cache.clear()
        _wrap_proc(p, m, rec, opts, spawned)
        if opts.get("run_dir_hook"):
            real = m.provider._safe_run_authoring

            def run_dir(users_dir, uid):
                out = real(users_dir, uid)
                if out is not None:
                    opts["run_dir_hook"](out)
                return out
            p.attr(m.provider, "_safe_run_authoring", run_dir)
        for mod, name, value in opts.get("consts", ()):
            p.attr(importlib.import_module(mod), name, value)
        for mod, name, value in opts.get("kwdefaults", ()):
            p.attr(getattr(importlib.import_module(mod), name), "__kwdefaults__", value)
        m.proxy_bypass.reset_base()
        with clean_environ(base_environ(tmp, bin_dir, opts)), capture_logs(rec):
            yield m
    finally:
        p.undo()
        _writable(tmp)
        m.proxy_bypass.reset_base()
        m.base._scope_kinds_cache.clear()
        for proc in spawned:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                subprocess.Popen.wait(proc, 5)


def _writable(root: Path) -> None:
    """読み取り専用にしたフォルダを書ける形に戻す。"""
    for dirpath, _dirs, _files in os.walk(root):
        with contextlib.suppress(OSError):
            os.chmod(dirpath, 0o755)


def digest(text) -> dict | None:
    if text is None:
        return None
    raw = text.encode("utf-8")
    return {"sha": hashlib.sha256(raw).hexdigest()[:16], "len": len(raw)}


class Norm:
    """一時フォルダ・資料の置き場・解釈系の場所と、乱数で決まる名前（作業領域・CODEX_HOME・最終メッセージ）を出た順の番号に置き換える。"""

    _RANDOM = (("run-", re.compile(r"run-[0-9a-f]{12}")), (".codexhome-", re.compile(r"\.codexhome-[0-9a-f]{12}")),
               ("last-message-", re.compile(r"last-message-[0-9a-f]{12}")))
    _NUMBERS = ((re.compile(r"elapsed=[0-9.]+s?"), "elapsed=<s>"), (re.compile(r"\bsid=\d+"), "sid=<pid>"),
                (re.compile(r"\bpid=\d+"), "pid=<pid>"), (re.compile(r"\bas-\d+\b"), "as-<n>"))

    def __init__(self, tmp: Path, repo: Path, bin_dir: Path, uid: str = "golden-u1"):
        ws = tmp / "users" / uid / "workspace"
        roots = [(str(ws), "<ws>"), (os.path.realpath(ws), "<ws>"), (str(bin_dir), "<codex-bin>"),
                 (os.path.realpath(bin_dir), "<codex-bin>"),
                 (str(tmp), "<tmp>"), (os.path.realpath(tmp), "<tmp>"), (str(repo), "<repo>"),
                 (sys.executable, "<python>"), (sys.prefix, "<venv>"), (sys.base_prefix if sys.base_prefix != sys.prefix else "", "<pybase>"),
                 *_DOC_ALIASES]
        self.roots = sorted({r for r in roots if r[0]}, key=lambda r: -len(r[0]))
        self.seen: dict = {}

    def text(self, s: str) -> str:
        for root, label in self.roots:
            s = s.replace(root, label)
        for prefix, rx in self._RANDOM:
            s = rx.sub(lambda mt, prefix=prefix: prefix + self._num(mt.group(0)), s)
        for rx, repl in self._NUMBERS:
            s = rx.sub(repl, s)
        return s

    def _num(self, name: str) -> str:
        return self.seen.setdefault(name, f"<{len(self.seen) + 1}>")

    def value(self, v):
        """JSON にできる値の中の文字列（鍵も）を全部ならす。"""
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, dict):
            return {self.text(str(k)): self.value(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [self.value(x) for x in v]
        if isinstance(v, (set, frozenset)):
            return sorted((self.value(x) for x in v), key=lambda x: json.dumps(x, ensure_ascii=False))
        if isinstance(v, Path):
            return self.text(v.as_posix())
        return v


def flat(v, depth: int = 0):
    """深さ 2 からの dict・list と、深さ 1 の小さいもの（120 字以下）を、鍵の並びを保った 1 行の JSON 文字列にする。"""
    if isinstance(v, (dict, list)) and v and depth >= 1:
        text = json.dumps(v, ensure_ascii=False)
        if depth >= 2 or len(text) <= 120:
            return "json:" + text
    if isinstance(v, dict):
        return {k: flat(x, depth + 1) for k, x in v.items()}
    if isinstance(v, list):
        return [flat(x, depth + 1) for x in v]
    return v


def _ms_masked(v):
    """経過のミリ秒（`phases_ms` の値）を印に置き換える。"""
    if isinstance(v, dict):
        return {k: ({p: "<ms>" for p in x} if k == "phases_ms" and isinstance(x, dict) else _ms_masked(x))
                for k, x in v.items()}
    if isinstance(v, list):
        return [_ms_masked(x) for x in v]
    return v


def compact_event(ev, norm: Norm):
    """イベント 1 件を比べる形にする（ノードと本文は 1 行の文字列・最後の結果は env と台帳の記録）。"""
    if not isinstance(ev, dict):
        return "other: " + norm.text(repr(ev))
    t = ev.get("type")
    if t == "node" and list(ev) == ["type", "id", "kind", "label", "detail", "status"]:
        return "node: " + " | ".join(norm.text(str(ev.get(k))) for k in ("id", "kind", "label", "detail", "status"))
    if t in ("answer_delta", "answer_partial") and list(ev) == ["type", "text"] and isinstance(ev["text"], str):
        return f"{t}: " + norm.text(ev["text"])
    if t == "_result":
        out = {"env": ev.get("env"), "decision": ev.get("decision")}
        if "investigation_record" in ev:
            rec = ev["investigation_record"]
            text = json.dumps(norm.value(rec), ensure_ascii=False)
            out["investigation_record"] = norm.value(rec) if len(text) <= 1500 else {"digest": digest(text)}
        return {"_result": flat(_ms_masked(norm.value(out)), 0)}
    return {"event": flat(_ms_masked(norm.value(ev)), 1)}


def _mcp_env(config: str | None) -> dict | None:
    if not config:
        return None
    try:
        env = tomllib.loads(config).get("mcp_servers", {}).get("sherpa", {}).get("env", {})
    except tomllib.TOMLDecodeError:
        return {"unparsable": True}
    return _env_digest(env)


def _env_digest(env: dict) -> dict:
    """道具のサーバーへ渡す env（config.toml の表・窓口の鍵の文脈）を、名前の一覧・置き場の値・残りの値の digest と、残す値にする。値はならしてから渡す。"""
    env = {k: ("<time>" if k in _TIME_MCP_ENV else v) for k, v in env.items()}
    kept = {k: env[k] for k in _KEEP_MCP_ENV if k in env}
    paths = json.dumps({k: env[k] for k in _PATH_MCP_ENV if k in env}, ensure_ascii=False)
    rest = json.dumps({k: v for k, v in env.items() if k not in kept and k not in _PATH_MCP_ENV}, ensure_ascii=False)
    return {"keys": digest("\n".join(env))["sha"], "paths": digest(paths)["sha"], "rest": digest(rest)["sha"], **kept}


def _short(d: dict | None) -> str | None:
    return None if d is None else f"sha256:{d['sha']} len:{d['len']}"


def compact_launch(rec: dict, norm: Norm) -> dict:
    """起動 1 回の記録を比べる形にする（大きい中身は SHA-256 と長さ・プロンプトは末尾も持つ）。"""
    cwd = norm.text(rec["cwd"])
    argv = [a if len(a) <= 240 else f"<long {_short(digest(a))}>"
            for a in (norm.text(x).replace(cwd, "<cwd>") for x in rec["argv"])]
    prompt = norm.text(rec["prompt"])
    config = norm.text(rec["config"]) if rec["config"] is not None else None
    if config:
        # 絶対パスの辞書順は作業場所で変わる。同じ拒否規則が連続する部分だけ順序をそろえる。
        config = re.sub(r'(?m)^(?:"<(?:repo|venv)>[^"\n]*" = "deny"\n)+',
                        lambda m: "".join(sorted(m[0].splitlines(keepends=True), key=lambda line: not line.startswith('"<venv>"'))),
                        config)
    agents = norm.text(rec["agents_md"]) if rec["agents_md"] is not None else None
    return {"argv": shlex.join(argv), "prompt": _short(digest(prompt)), "prompt_tail": prompt[-60:],
            "cwd": cwd, "codex_home": norm.text(rec["codex_home"]) if rec["codex_home"] else None,
            "config": _short(digest(config)), "mcp_env": json.dumps(_mcp_env(config), ensure_ascii=False),
            "agents_md": _short(digest(agents)),
            "skills": _short(digest(" ".join(rec["skills"]))),
            "env_keys": " ".join(k for k in rec["env_keys"] if not k.startswith("__CF")),
            "files": " ".join(norm.value(rec["files"]))}


def compact_launches(recs: list, norm: Norm) -> list:
    """起動の記録の列。2 回目からは、前の起動と同じ欄を `same` に名前だけ並べる。"""
    out, prev = [], None
    for rec in recs:
        cur = compact_launch(rec, norm)
        if prev is None:
            out.append(cur)
        else:
            row = {k: v for k, v in cur.items() if prev.get(k) != v}
            row["same"] = " ".join(k for k in cur if prev.get(k) == cur[k])
            out.append(row)
        prev = cur
    return out


def tree(root: Path, norm: Norm) -> list:
    """ターン後の置き場の木（フォルダは `/` 終わり・ファイルは大きさと SHA-256 の頭・配備したスキルは件数だけ）。"""
    out: list = []
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        rel = os.path.relpath(dirpath, root)
        if Path(rel).name == ".agents":
            count = sum(len(f) for _, _, f in os.walk(dirpath))
            out.append(f"{norm.text(rel)}/ ({count} files)")
            dirnames[:] = []
            continue
        if rel != ".":
            out.append(norm.text(rel) + "/")
        for name in sorted(filenames):
            full = Path(dirpath) / name
            try:
                data = full.read_bytes() if full.is_file() and not full.is_symlink() else b""
            except OSError as e:
                out.append(f"{norm.text(os.path.join(rel, name))} {type(e).__name__}")
                continue
            with contextlib.suppress(UnicodeDecodeError):
                data = norm.text(data.decode("utf-8")).encode("utf-8")
            out.append(f"{norm.text(os.path.join(rel, name))} {len(data)} {hashlib.sha256(data).hexdigest()[:12]}")
    return sorted(out)


def _ctx(m, rec: Recorder, spec: dict):
    """ターンの依頼（`Ctx`）。資料フォルダは開発用の v1・調べ方は `lens`。"""
    lens = spec.get("lens", "qa")
    sm = dict(spec.get("scope_meta") or {})  # 範囲の指定が無いケースは全体（明示）で流す。個人ワークスペースだけのケースは未選択
    source = "none" if spec.get("personal_only") else "explicit" if sm.get("scope_paths") else "all"
    sm = {"world": "v1", "scope_paths": [], "source": sm.pop("source", source), "layer": "both", **sm}
    return m.agents.Ctx(
        message=spec.get("message", "請求の締め処理の流れを教えて"), world="v1",
        route=lambda msg: {"lens": lens, "input": msg, "reason": "golden", "confident": True},
        personal_only=bool(spec.get("personal_only")), uid=spec.get("uid", "golden-u1"),
        make_sources=make_sources_fake(rec, spec.get("sources", "ok")),
        scope_meta=sm, personal=spec.get("personal", False),
        personal_facts=spec.get("personal_facts", ""), history=spec.get("history"),
        conversation_id=spec.get("conversation_id"), codex_session_id=spec.get("codex_session_id"),
        codex_usage_prev_total=spec.get("usage_prev_total"), doc_focus=spec.get("doc_focus", False),
        stop_event=threading.Event() if spec.get("stop_after") else None)


_GATHER = ("node: understand | think | 質問を理解 | ご質問を確認しています | active",
           "node: understand | think | 質問を理解 | 内容を把握しました | done",
           "node: intent | think | 意図を特定 | 何を調べるか決めています | active")
_GATHER_INTENT = "node: intent | think | 意図を特定 | "
_GATHER_LAST = "node: codex | think | Codex が調べる | 資料を調べています | active"


def fold_gather(events: list) -> list:
    """前段の決まった 5 ノード（質問の理解・意図の特定・Codex の開始）がそのとおりなら 1 行にまとめる（違えばそのまま）。"""
    head = events[:5]
    if (len(head) == 5 and tuple(head[:3]) == _GATHER and isinstance(head[3], str)
            and head[3].startswith(_GATHER_INTENT) and head[3].endswith(" | done") and head[4] == _GATHER_LAST):
        return [f"前段 5 ノード: {head[3][len(_GATHER_INTENT):-len(' | done')]}", *events[5:]]
    return events


def _consume(gen, ctx, spec: dict, norm: Norm) -> tuple[list, str | None]:
    """イベントを読み切る（`close_after` 件で閉じる・`stop_after` 件で停止を立てる）。例外は型と文で返す。"""
    events: list = []
    try:
        for ev in gen:
            events.append(compact_event(ev, norm))
            if spec.get("close_after") == len(events):
                gen.close()
                return events, "closed"
            if spec.get("stop_after") == len(events):
                ctx.stop_event.set()
    except Exception as e:  # noqa: BLE001
        return events, f"{type(e).__name__}: {norm.text(str(e))}"
    return events, None


def compact_db_row(row: list, norm: Norm) -> list:
    """境界の 1 行をならす。鍵の発行の行の文脈は `_env_digest` の形にする（名前の一覧は行の 5 つ目に別にある）。"""
    out = norm.value(row)
    if out and out[0] == "mcp_key_issue" and len(out) > 5 and isinstance(out[5], dict):
        out[5] = _env_digest(out[5])
    return out


def run_turn(m, tmp: Path, rec: Recorder, rec_path: Path, spec: dict, norm: Norm) -> dict:
    """1 ターンを流し、記録を返す。"""
    rec.reset()
    ctx = _ctx(m, rec, spec)
    events, ended = _consume(m.agents.CodexProvider(system_settings=spec.get("settings")).run(ctx), ctx, spec, norm)
    out = {"events": fold_gather(events)}
    if ended:
        out["ended"] = ended
    out["launches"] = compact_launches(fake.launches(rec_path), norm)
    out["logs"] = [f"{name} {level} {norm.text(text)}" for name, level, text in rec.logs]
    out["db"] = [json.dumps(compact_db_row(r, norm), ensure_ascii=False) for r in rec.db]
    out["make_sources"] = [" ".join(ids) for ids in rec.sources]
    out["proc"] = " → ".join(rec.proc)
    out["tree"] = tree(tmp / "users", norm)
    return out


def run(tmp: Path, turns: list, opts: dict) -> dict:
    """ターンの列を同じ置き場で順に流す。ターンごとの `steps` は偽の codex の手順。"""
    repo = Path(importlib.import_module("sherpa").__file__).resolve().parents[1]
    bin_dir, rec_path = fake.install(tmp, turns[0].get("steps", []), broken=opts.get("broken_codex", False))
    norm = Norm(tmp, repo, bin_dir)
    spawned: list = []
    outs: list = []
    rec = Recorder()
    with boundaries(tmp, bin_dir, rec, opts, spawned) as m, _held(m, opts.get("hold_conversation")):
        if opts.get("before"):
            opts["before"](tmp / "users")
        for i, spec in enumerate(turns):
            if i:
                fake.reset_launches(rec_path, spec.get("steps", []))
            outs.append(run_turn(m, tmp, rec, rec_path, spec, norm))
    return {"turns": outs} if len(outs) > 1 else outs[0]


@contextlib.contextmanager
def _held(m, conversation_id):
    """同じ会話の別の回答が実行中の形（会話のロックを持ったまま）にする。"""
    if conversation_id is None:
        yield
        return
    lock = m.turn_prepare._conversation_lock(conversation_id)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
