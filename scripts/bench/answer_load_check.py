#!/usr/bin/env python3
"""回答を同時に流して、プロセスごとの CPU 時間・RSS、API の応答、出来事の件数とバイト、ターンの時間、道具の窓口の混雑を測る。
API（uvicorn）・回答のワーカー（`sherpa.answer_worker` があるときだけ）・道具の窓口を別のプロセスとして起こし、HTTP の API だけで
ログイン → 送信（`POST /chat/turns`）→ 購読（`GET /chat/turns/{id}/stream`）を流す。モデルは 127.0.0.1 の偽の Responses API
（台本どおりに道具を呼んでから文字の回答を返す）で、本物の Codex CLI をそこへ向ける。実 API は呼ばない。
合否は付けない（表だけ）。終了コード 1 は、ターンが終わらない・失敗の出来事で終わった・送信が断られた・プロセスが落ちた・プロセスが残った、だけ。
設計: docs/design/codex.md「MCP の道具」

実行: `make answer-load ARGS="--levels 1,2"`（準備: 127.0.0.1:5432 の開発用 PostgreSQL。専用の DB `sherpa_answer_load` を作って使う）
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import http.client
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

LOAD_DB = "sherpa_answer_load"
USER_PREFIX = "answer-load-"
PASSWORD = "answer-load-check-pass"   # 専用の DB の確かめ用の利用者だけに使う
WORLD = "v1"
FAKE_MODEL = "fake-deployment"
FAKE_KEY = "answer-load-dummy-key"
QUESTION = "answer-load-check の質問です。請求の締めの流れを短く答えてください。"
FINAL_TEXT = "answer-load-check の偽の回答です。"
WORKER_MODULE = "sherpa.answer_worker"
CATEGORIES = ("api", "worker", "window", "children")
CAT_LABELS = {"api": "API", "worker": "回答のワーカー", "window": "道具の窓口", "children": "子（Codex ほか）"}
TERMINAL = ("answer", "error", "stopped", "question")
START_SEC = 60.0
WORKER_READY_SEC = 30.0
_STRIP_ENV = ("OPENAI_", "SHERPA_", "AZURE_OPENAI")
_GREP_WORDS = ("請求書", "BILLGEN", "締め", "TAX-CPY")
_FULLTEXT_WORDS = ("請求", "締め処理", "税計算")
_NAME_WORDS = ("BILLGEN", "NIGHTLY", "TAX-CPY")


# ---------------------------------------------------------------------------
# 純粋な部分（ps の読み取り・集計・SSE・表）
# ---------------------------------------------------------------------------

def parse_cpu_time(text: str) -> float:
    """`ps -o time=` の値（`MM:SS.ss`・`HH:MM:SS`・`D-HH:MM:SS`）を秒にする。読めなければ 0。"""
    text = text.strip()
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d) if d.isdigit() else 0
    try:
        parts = [float(p) for p in text.split(":")]
    except ValueError:
        return 0.0
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return days * 86400 + sec


PS_FIELDS = "pid=,ppid=,pgid=,rss=,time=,lstart=,comm="


def parse_ps(text: str) -> list[dict]:
    """`ps -A -o PS_FIELDS`（`LC_ALL=C`・起動時刻は 5 語）の出力を行の辞書にする。"""
    rows = []
    for line in text.splitlines():
        f = line.split(None, 10)
        if len(f) < 10 or not all(x.isdigit() for x in f[:4]):
            continue
        rows.append({"pid": int(f[0]), "ppid": int(f[1]), "pgid": int(f[2]), "rss_kb": int(f[3]),
                     "cpu": parse_cpu_time(f[4]), "started": " ".join(f[5:10]), "comm": f[10] if len(f) > 10 else ""})
    return rows


def parse_identities(text: str) -> set[tuple[int, str]]:
    """`ps -A -o pid=,lstart=`（`LC_ALL=C`）の出力を (pid, 起動時刻) の組の集合にする。"""
    out = set()
    for line in text.splitlines():
        f = line.split()
        if len(f) == 6 and f[0].isdigit():
            out.add((int(f[0]), " ".join(f[1:])))
    return out


def _ps(fields: str) -> str:
    return subprocess.run(["ps", "-A", "-o", fields], capture_output=True, text=True, check=False,
                          env={**os.environ, "LC_ALL": "C"}).stdout


def classify(rows: list[dict], api: int, worker: int | None, window_pgid: int | None) -> dict[int, str]:
    """pid → 区分。API・ワーカーはその pid、窓口はそのプロセスグループ、子は API かワーカーの子孫（Codex など）。"""
    parent = {r["pid"]: r["ppid"] for r in rows}
    roots = {api} | ({worker} if worker else set())
    cats: dict[int, str] = {}
    for r in rows:
        pid = r["pid"]
        if pid == api:
            cats[pid] = "api"
        elif worker and pid == worker:
            cats[pid] = "worker"
        elif window_pgid and r["pgid"] == window_pgid:
            cats[pid] = "window"
        else:
            seen, p = set(), parent.get(pid)
            while p and p not in seen and p not in roots:
                seen.add(p)
                p = parent.get(p)
            if p in roots:
                cats[pid] = "children"
    return cats


class Usage:
    """1 秒ごとの標本から、区分ごとの CPU 時間の増え分・RSS の合計の最大・プロセスの数の最大を出す。"""

    def __init__(self):
        self.base: dict[int, float] = {}
        self.last: dict[int, tuple[str, float]] = {}
        self.peak_rss = {c: 0 for c in CATEGORIES}
        self.peak_procs = {c: 0 for c in CATEGORIES}
        self.samples = 0

    def add(self, rows: list[dict], cats: dict[int, str]) -> dict[str, dict]:
        """標本 1 回分を足し、その時点の区分ごとの {procs, rss_kb, cpu} を返す（CSV 用）。"""
        first = self.samples == 0
        self.samples += 1
        now = {c: {"procs": 0, "rss_kb": 0, "cpu": 0.0} for c in CATEGORIES}
        for r in rows:
            cat = cats.get(r["pid"])
            if cat is None:
                continue
            if first:
                self.base[r["pid"]] = r["cpu"]
            prev = self.last.get(r["pid"])
            self.last[r["pid"]] = (cat, max(r["cpu"], prev[1] if prev else 0.0))
            now[cat]["procs"] += 1
            now[cat]["rss_kb"] += r["rss_kb"]
            now[cat]["cpu"] += r["cpu"]
        for c in CATEGORIES:
            self.peak_rss[c] = max(self.peak_rss[c], now[c]["rss_kb"])
            self.peak_procs[c] = max(self.peak_procs[c], now[c]["procs"])
        return now

    def summary(self) -> dict[str, dict]:
        cpu = {c: 0.0 for c in CATEGORIES}
        for pid, (cat, sec) in self.last.items():
            cpu[cat] += max(0.0, sec - self.base.get(pid, 0.0))
        return {c: {"cpu_sec": round(cpu[c], 2), "rss_max_kb": self.peak_rss[c], "procs_max": self.peak_procs[c]}
                for c in CATEGORIES}


def percentiles(values: list[float]) -> dict:
    """中央値・95%・最大（近い順位の値）。空なら None。"""
    v = sorted(values)
    if not v:
        return {"n": 0, "p50": None, "p95": None, "max": None}

    def at(p):
        return v[min(len(v) - 1, int(p * len(v)))]
    return {"n": len(v), "p50": at(0.50), "p95": at(0.95), "max": v[-1]}


def sse_payloads(lines):
    """SSE の行の並びから `data:` の中身を 1 件ずつ返す（コメント行・空行は飛ばす）。"""
    buf: list[str] = []
    for line in lines:
        line = line.rstrip("\r\n")
        if line.startswith("data:"):
            buf.append(line[5:].lstrip(" "))
        elif line == "" and buf:
            yield "\n".join(buf)
            buf = []
    if buf:
        yield "\n".join(buf)


def turn_failure(event: dict) -> str | None:
    """終わりの出来事が失敗なら理由を返す。"""
    kind = event.get("type")
    if kind in ("error", "stopped"):
        return f"{kind}: {str(event.get('message') or '')[:120]}"
    if kind == "answer":
        ans = ((event.get("message") or {}).get("answer")) or {}
        if ans.get("completion") == "failed" or ans.get("agentic_failure") == "error":
            return f"answer: completion={ans.get('completion')} agentic_failure={ans.get('agentic_failure')}"
    return None


def _num(v, fmt: str = "{:.2f}") -> str:
    return "-" if v is None else fmt.format(v)


def _mb(kb: int) -> str:
    return f"{kb / 1024:.0f}"


def render_table(meta: dict, levels: list[dict]) -> str:
    """測った値を Markdown の表にする。"""
    out = ["## 回答の同時実行の測定", ""]
    out += [f"- {k}: {v}" for k, v in meta.items()]
    out += ["", "### ターン（秒・件・バイト）", "",
            "| 同時 | 完了 | 失敗 | ターンの秒 中央値／最大 | 最初の出来事まで 中央値／最大 | 出来事の件数 中央値／最大 | バイト 中央値／最大 | 全件の秒 |",
            "|---:|---:|---:|---|---|---|---|---:|"]
    for lv in levels:
        t, f, n, b = lv["turn_sec"], lv["first_sec"], lv["events"], lv["bytes"]
        out.append(f"| {lv['concurrency']} | {lv['done']} | {lv['failed']} | {_num(t['p50'])}／{_num(t['max'])} | "
                   f"{_num(f['p50'])}／{_num(f['max'])} | {_num(n['p50'], '{:.0f}')}／{_num(n['max'], '{:.0f}')} | "
                   f"{_num(b['p50'], '{:.0f}')}／{_num(b['max'], '{:.0f}')} | {lv['wall_sec']:.1f} |")
    out += ["", "### プロセス（測った区間の CPU 時間の増え分 秒／RSS の合計の最大 MB／プロセスの数の最大）", "",
            "| 同時 | " + " | ".join(CAT_LABELS[c] for c in CATEGORIES) + " |",
            "|---:|" + "---|" * len(CATEGORIES)]
    for lv in levels:
        cells = [f"{u['cpu_sec']:.1f}／{_mb(u['rss_max_kb'])}／{u['procs_max']}" for u in (lv["usage"][c] for c in CATEGORIES)]
        out.append(f"| {lv['concurrency']} | " + " | ".join(cells) + " |")
    out += ["", "### API の応答（`/healthz` を 0.5 秒ごと・ミリ秒）", "",
            "| 同時 | 回数 | 中央値 | 95% | 最大 | 失敗 |", "|---:|---:|---:|---:|---:|---:|"]
    for lv in levels:
        h = lv["healthz_ms"]
        out.append(f"| {lv['concurrency']} | {h['n']} | {_num(h['p50'], '{:.1f}')} | {_num(h['p95'], '{:.1f}')} | "
                   f"{_num(h['max'], '{:.1f}')} | {lv['healthz_failed']} |")
    out += ["", "### 道具の窓口（混雑・プールの失敗は偽のモデルに戻った道具の出力で数える。時間は窓口が受けてから返すまで＝待ち＋実行・ミリ秒）", "",
            "| 同時 | 道具の出力 | 混雑 | プールの失敗 | そのほかのエラー | 窓口の時間 中央値／95%／最大 |", "|---:|---:|---:|---:|---:|---|"]
    for lv in levels:
        w, m = lv["window"], lv["window_ms"]
        out.append(f"| {lv['concurrency']} | {w['outputs']} | {w['busy']} | {w['pool_failed']} | {w['other_error']} | "
                   f"{_num(m['p50'], '{:.0f}')}／{_num(m['p95'], '{:.0f}')}／{_num(m['max'], '{:.0f}')} |")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# 偽のモデル（台本どおりに道具を呼び、応答ごとに少し待つ）
# ---------------------------------------------------------------------------

class FakeModel:
    """127.0.0.1 の偽の Responses API。受け取った道具の出力の数で台本の次の段を選ぶ（会話をまたいで状態を持たない）。"""

    def __init__(self, delay: float, grep: int, fulltext: int, names: int):
        from http.server import ThreadingHTTPServer
        import mcp_http_live_check as live
        self.delay = delay
        self.steps = ([live._Step("mcp", name="ripgrep_search", arguments={"query": _GREP_WORDS[i % len(_GREP_WORDS)]}) for i in range(grep)]
                      + [live._Step("mcp", name="es_search", arguments={"query": _FULLTEXT_WORDS[i % len(_FULLTEXT_WORDS)]}) for i in range(fulltext)]
                      + [live._Step("mcp", name="name_lookup", arguments={"name": _NAME_WORDS[i % len(_NAME_WORDS)]}) for i in range(names)])
        self.lock = threading.Lock()
        self.requests = 0
        self.seen: set[str] = set()
        self.outputs: list[tuple[float, str]] = []   # (時刻, 区分)
        self.missing: set[str] = set()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _model_handler(self))
        self.server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/openai/v1"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def plan(self, tools) -> list:
        """要求に載った tools の一覧にある道具の段だけを残す（全文検索の道具が無い構成では飛ばす）。"""
        import mcp_http_live_check as live
        have = {(ns, s.get("name")) for ns, s in tools}
        keep = [s for s in self.steps if (live._MCP_NAMESPACE, s.name) in have]
        with self.lock:
            self.missing |= {s.name for s in self.steps if (live._MCP_NAMESPACE, s.name) not in have}
        return keep

    def record(self, items: list[dict]) -> None:
        import mcp_http_live_check as live
        now = time.time()
        with self.lock:
            self.requests += 1
            for it in items:
                cid = str(it.get("call_id") or "")
                if it.get("type") != "function_call_output" or not cid or cid in self.seen:
                    continue
                self.seen.add(cid)
                err = live._tool_result_error(live._output_text(it)) or ""
                self.outputs.append((now, "busy" if err == "tool_busy" else "pool_failed" if err == "tool_pool_failed"
                                     else "other_error" if err else "ok"))

    def window_counts(self, since: float) -> dict:
        with self.lock:
            kinds = [k for t, k in self.outputs if t >= since]
        return {"outputs": len(kinds), **{k: kinds.count(k) for k in ("busy", "pool_failed", "other_error")}}


def _model_handler(model: FakeModel):
    from http.server import BaseHTTPRequestHandler
    from scripts.dev import codex_compat as cc
    import mcp_http_live_check as live
    st = cc._FakeState()
    st.json_answer, st.answer_text = True, FINAL_TEXT
    final_text = cc._headline_payload(st)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {}
            items = [i for i in (body.get("input") or []) if isinstance(i, dict)]
            model.record(items)
            tools = live._flat_tools(body.get("tools"))
            step = live._step_at(model.plan(tools), sum(1 for i in items if i.get("type") == "function_call_output"))
            calls = live._build_calls(step, tools, live._ModelState([])) if step is not None else []
            time.sleep(model.delay)
            self.send_response(200)
            for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache"), ("Connection", "close")):
                self.send_header(k, v)
            self.end_headers()
            _write_response(self.wfile, body.get("model"), calls, final_text)

    return Handler


def _write_response(wfile, model_name, calls: list[dict], final_text: str) -> None:
    """Responses API の SSE（作成 → 道具の呼び出しか文字の回答 → 完了）を書く。"""
    def sse(event: str, data: dict) -> None:
        wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode("utf-8"))
        wfile.flush()

    base = {"id": f"resp_{uuid.uuid4().hex[:24]}", "object": "response", "model": model_name,
            "status": "in_progress", "output": []}
    usage = {"input_tokens": 12, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 6,
             "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 18}
    sse("response.created", {"type": "response.created", "response": base})
    if calls:
        for n, call in enumerate(calls):
            sse("response.output_item.added", {"type": "response.output_item.added", "output_index": n,
                                               "item": dict(call, status="in_progress")})
            sse("response.output_item.done", {"type": "response.output_item.done", "output_index": n, "item": call})
        done_items = calls
    else:
        item_id = f"msg_{uuid.uuid4().hex[:24]}"
        sse("response.output_item.added", {"type": "response.output_item.added", "output_index": 0,
                                           "item": {"id": item_id, "type": "message", "status": "in_progress",
                                                    "role": "assistant", "content": []}})
        sse("response.output_text.delta", {"type": "response.output_text.delta", "item_id": item_id,
                                           "output_index": 0, "content_index": 0, "delta": final_text})
        sse("response.output_text.done", {"type": "response.output_text.done", "item_id": item_id,
                                          "output_index": 0, "content_index": 0, "text": final_text})
        done = {"id": item_id, "type": "message", "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": final_text, "annotations": []}]}
        sse("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": done})
        done_items = [done]
    sse("response.completed", {"type": "response.completed",
                               "response": dict(base, status="completed", output=done_items, usage=usage)})


# ---------------------------------------------------------------------------
# 準備（専用の DB・利用者・全体設定）とプロセス
# ---------------------------------------------------------------------------

def _dsn(db: str = LOAD_DB) -> str:
    import mcp_http_live_check as live
    return live._live_dsn().replace(f"dbname={live.LIVE_DB}", f"dbname={db}")


def _ensure_db() -> None:
    """専用の DB を（無ければ）作る。ほかの DB には触らない。"""
    import psycopg
    with psycopg.connect(_dsn("postgres"), autocommit=True, connect_timeout=5) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (LOAD_DB,)).fetchone():
            c.execute(f'CREATE DATABASE "{LOAD_DB}"')


def _child_env(workdir: Path, mcp_port: int) -> dict:
    """子のプロセスへ渡す環境。OpenAI・Sherpa の設定の環境変数を外し、専用の DB・一時の置き場・HTTP の窓口に向ける。
    守ること: `CODEX_HOME` も一時の置き場へ向ける（利用者のホームの `~/.codex` の認証のファイルをターンへつながせない）。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith(_STRIP_ENV)}
    codex_bin = ROOT / "tools" / "codex" / "bin"
    if _codex_local_complete():
        env["PATH"] = f"{codex_bin}{os.pathsep}{env.get('PATH', '')}"
    env.update({"SHERPA_PG_DSN": _dsn(), "SHERPA_USERS_DIR": str(workdir / "users"),
                "SHERPA_DERIVED_DIR": str(workdir / "derived"), "RUN_DIR": str(workdir / "run"),
                "CODEX_HOME": str(workdir / "codex-home"),
                "SHERPA_MCP_HTTP_PORT": str(mcp_port),
                "SHERPA_USE_FIXTURES": "1", "SHERPA_ENV": "development", "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1", "MALLOC_ARENA_MAX": os.environ.get("MALLOC_ARENA_MAX", "2")})
    return env


def _codex_local_complete() -> bool:
    """`scripts/lib/run-common.sh` の `sherpa_codex_local_complete` と同じ判定（固定版の Codex 一式がそろっているか）。"""
    t = ROOT / "tools" / "codex"
    need = [t / "bin" / "codex", t / "bin" / "codex-code-mode-host", t / "codex-path" / "rg",
            t / "codex-resources" / "zsh" / "bin" / "zsh"]
    if sys.platform.startswith("linux"):
        need.append(t / "codex-resources" / "bwrap")
    return all(os.access(p, os.X_OK) for p in need)


def _prepare_db(fake_url: str, users: int, global_limit: int) -> None:
    """全体設定（偽の接続先・偽のモデル・同時の上限）と、同時の数だけの利用者（頭脳は Codex）を専用の DB に書く。"""
    from scripts.dev import codex_compat as cc
    from sherpa import auth, store
    from sherpa.store import db
    from sherpa.store import users as store_users
    db.init_schema()
    updates = {"cloud_provider": "openai", "openai_endpoint_kind": "custom", "openai_base_url": fake_url,
               "openai_auth_header": "bearer", "openai_api_version": "", "openai_api_key": FAKE_KEY,
               "model_catalog": {"codex": {"codex": {"allowed": [FAKE_MODEL], "default": FAKE_MODEL}}},
               "chat_max_turns_global": global_limit}
    with cc._patched_https_gate():
        store.set_system_settings(None, updates, secret_keys=frozenset({"openai_api_key"}))
    pw = auth.hash_password(PASSWORD)
    for i in range(users):
        uid = f"{USER_PREFIX}{i}"
        store_users.create_user(uid, display_name=uid, password_hash=pw, must_change_password=False)
        store.update_settings(uid, agent="codex")


class Child:
    """API・回答のワーカーを別のプロセスグループで起こす。"""

    def __init__(self, name: str, argv: list[str], env: dict, log: Path):
        self.name, self.argv, self.env, self.log_path = name, argv, env, log
        self.proc: subprocess.Popen | None = None
        self.pgid = 0

    def start(self) -> None:
        with open(self.log_path, "wb") as log:
            self.proc = subprocess.Popen(self.argv, env=self.env, cwd=str(ROOT), stdout=log,
                                         stderr=subprocess.STDOUT, start_new_session=True)
        self.pgid = self.proc.pid

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def tail(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-400:].replace("\n", " | ")
        except OSError:
            return "(ログなし)"

def _group_alive(pgid: int) -> list[int]:
    """プロセスグループのうち、ゾンビでないプロセスの pid。"""
    out = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, check=False).stdout
    rows = [line.split() for line in out.splitlines()]
    return [int(r[0]) for r in rows if len(r) == 3 and r[1] == str(pgid) and not r[2].startswith("Z")]


def stop_group(proc: subprocess.Popen | None, pgid: int) -> bool:
    """SIGTERM で 15 秒・SIGKILL で 5 秒待つ。親が終わり、グループに（ゾンビでない）プロセスが残らなければ True。"""
    if proc is None:
        return True
    for sig, wait in ((signal.SIGTERM, 15.0), (signal.SIGKILL, 5.0)):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, sig)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0.2)
            if proc.poll() is not None and not _group_alive(pgid):
                return True
    return proc.poll() is not None and not _group_alive(pgid)


def _no_reconcile(reflect: bool = True) -> dict:
    """孤児の派生物の掃除の代わり。何も消さない。"""
    return {"skipped": "answer_load_check", "deleted": []}


def _guard_child_process() -> None:
    """API・回答のワーカーのプロセスの中だけ、① https 必須の確かめを外す ② 孤児の派生物の掃除（ES・Neo4j・派生を消す）を止める。
    守ること: 専用の DB には登録が無いので、掃除を止めないと開発用の ES の索引・Neo4j のグラフを孤児として消す。"""
    from sherpa import llm, reconcile
    llm.assert_openai_base_url_allowed = lambda base: None
    reconcile.reconcile_derivatives = _no_reconcile


def _serve_api(port: int) -> None:
    """`--serve-api`: `_guard_child_process` の後、`scripts/run-api.sh` と同じ引数で uvicorn を起こす。"""
    _guard_child_process()
    sys.argv = ["uvicorn", "sherpa.api:app", "--host", "127.0.0.1", "--port", str(port), "--workers", "1",
                "--timeout-graceful-shutdown", "10"]
    import runpy
    runpy.run_module("uvicorn", run_name="__main__", alter_sys=True)


def _serve_worker() -> None:
    """`--serve-worker`: `_guard_child_process` の後、`python -m sherpa.answer_worker` と同じ入口を起こす。"""
    _guard_child_process()
    sys.argv = [WORKER_MODULE]
    import runpy
    runpy.run_module(WORKER_MODULE, run_name="__main__", alter_sys=True)


def _wait_http(port: int, child: Child, path: str = "/healthz") -> str | None:
    """`path` が 200 を返すまで待つ。起こせなければ理由を返す。"""
    deadline = time.monotonic() + START_SEC
    while time.monotonic() < deadline:
        if not child.alive():
            return f"{child.name} が起動直後に終わりました: {child.tail()}"
        with contextlib.suppress(OSError, http.client.HTTPException):
            if _request(port, "GET", path, timeout=2)[0] == 200:
                return None
        time.sleep(0.3)
    return f"{child.name} が {START_SEC:.0f} 秒以内に応答しませんでした: {child.tail()}"


# ---------------------------------------------------------------------------
# HTTP の利用者（ログイン → 送信 → 購読）
# ---------------------------------------------------------------------------

def _request(port: int, method: str, path: str, body: dict | None = None, cookie: str = "",
             timeout: float = 30) -> tuple[int, dict, bytes]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if cookie:
            headers["Cookie"] = cookie
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers)
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def _login(port: int, uid: str) -> str:
    status, headers, data = _request(port, "POST", "/auth/login", {"username": uid, "password": PASSWORD})
    if status != 200:
        raise RuntimeError(f"ログインできませんでした（{uid}・{status}: {data[:200]!r}）")
    return headers.get("set-cookie", "").split(";", 1)[0]


def _run_turn(port: int, cookie: str, timeout: float, start: threading.Barrier, out: dict) -> None:
    """1 ターンを送信して終わりの出来事まで購読し、時間・件数・バイトを `out` に書く。"""
    start.wait()
    t0 = time.monotonic()
    out.update(events=0, bytes=0, first=None, end=None, failure=None)
    try:
        status, _, data = _request(port, "POST", "/chat/turns", {"message": QUESTION, "world": WORLD, "scope_all": True}, cookie)
        if status != 200:
            out["failure"] = f"送信が断られました（{status}: {data[:200]!r}）"
            return
        turn_id = json.loads(data)["turn_id"]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        try:
            c.request("GET", f"/chat/turns/{turn_id}/stream?cursor=0", headers={"Cookie": cookie})
            r = c.getresponse()
            lines = (raw.decode("utf-8", "replace") for raw in iter(r.readline, b""))
            for payload in sse_payloads(lines):
                now = time.monotonic() - t0
                out["events"] += 1
                out["bytes"] += len(payload.encode("utf-8"))
                out["first"] = out["first"] if out["first"] is not None else now
                event = json.loads(payload)
                if event.get("type") in TERMINAL:
                    out["end"], out["failure"] = now, turn_failure(event)
                if now > timeout:
                    break
        finally:
            c.close()
        if out["end"] is None:
            out["failure"] = "終わりの出来事が来ないまま購読が切れました"
    except Exception as e:
        out["failure"] = f"{type(e).__name__}: {str(e)[:160]}"


class Sampler:
    """測っている間、1 秒ごとの ps と 0.5 秒ごとの `/healthz` を取る。"""

    def __init__(self, port: int, api: Child, worker: Child | None, window, level: int, csv_rows: list):
        self.port, self.api, self.worker, self.window = port, api, worker, window
        self.level, self.csv_rows = level, csv_rows
        self.usage = Usage()
        self.healthz: list[float] = []
        self.healthz_failed = 0
        self.died: list[str] = []
        self.child_keys: set[tuple[int, str]] = set()
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._ps_loop, daemon=True),
                         threading.Thread(target=self._healthz_loop, daemon=True)]
        self.t0 = time.monotonic()

    def _ps_loop(self) -> None:
        while True:
            rows = parse_ps(_ps(PS_FIELDS))
            cats = classify(rows, self.api.proc.pid, self.worker.proc.pid if self.worker else None, self.window.pgid)
            self.child_keys |= {(r["pid"], r["started"]) for r in rows if cats.get(r["pid"]) == "children"}
            now = self.usage.add(rows, cats)
            t = round(time.monotonic() - self.t0, 1)
            self.csv_rows += [[self.level, t, c, v["procs"], v["rss_kb"], round(v["cpu"], 2)] for c, v in now.items()]
            for name, proc in (("API", self.api.proc), ("回答のワーカー", self.worker.proc if self.worker else None),
                               ("道具の窓口", self.window.proc)):
                if proc is not None and proc.poll() is not None and name not in self.died:
                    self.died.append(name)
            if self._stop.wait(1.0):
                return

    def _healthz_loop(self) -> None:
        while not self._stop.is_set():
            t = time.perf_counter()
            try:
                ok = _request(self.port, "GET", "/healthz", timeout=10)[0] == 200
            except (OSError, http.client.HTTPException):
                ok = False
            if ok:
                self.healthz.append((time.perf_counter() - t) * 1000)
            else:
                self.healthz_failed += 1
            self._stop.wait(0.5)

    def __enter__(self):
        for t in self._threads:
            t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        for t in self._threads:
            t.join(15)


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------

def _run_level(n: int, ctx: dict, problems: list) -> dict:
    """同時 n 件を流し、1 段の結果を返す。"""
    port = ctx["port"]
    cookies = [_login(port, f"{USER_PREFIX}{i}") for i in range(n)]
    results = [{} for _ in range(n)]
    barrier = threading.Barrier(n + 1)
    since = time.time()
    threads = [threading.Thread(target=_run_turn, args=(port, cookies[i], ctx["timeout"], barrier, results[i]), daemon=True)
               for i in range(n)]
    with Sampler(port, ctx["api"], ctx["worker"], ctx["window"], n, ctx["csv"]) as s:
        for t in threads:
            t.start()
        barrier.wait()
        t0 = time.monotonic()
        for t in threads:
            t.join(max(1.0, ctx["timeout"] + 30 - (time.monotonic() - t0)))
        wall = time.monotonic() - t0
        time.sleep(1.5)   # 守ること: 終わった直後の標本を 1 回は取る
    ctx["child_keys"] |= s.child_keys
    failed = [r.get("failure") or "終わりませんでした" for r in results if r.get("failure") or r.get("end") is None]
    problems += [f"同時 {n}: {f}" for f in sorted(set(failed))]
    problems += [f"同時 {n}: {name} のプロセスが落ちました" for name in s.died]
    window_ms = [(r["t1"] - r["t0"]) * 1000 for r in ctx["window"].call_rows() if r["t0"] >= since]
    return {"concurrency": n, "done": n - len(failed), "failed": len(failed), "wall_sec": wall,
            "turn_sec": percentiles([r["end"] for r in results if r.get("end") is not None]),
            "first_sec": percentiles([r["first"] for r in results if r.get("first") is not None]),
            "events": percentiles([r["events"] for r in results if "events" in r]),
            "bytes": percentiles([r["bytes"] for r in results if "bytes" in r]),
            "usage": s.usage.summary(), "samples": s.usage.samples,
            "healthz_ms": percentiles(s.healthz), "healthz_failed": s.healthz_failed,
            "window": ctx["fake"].window_counts(since), "window_ms": percentiles(window_ms),
            "turns": results}


def _args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="回答を同時に流して資源と応答を測る（偽のモデル・専用の DB）")
    ap.add_argument("--levels", default="1,8,16,30", help="同時の数（カンマ区切り・順に流す）")
    ap.add_argument("--delay", type=float, default=2.0, help="偽のモデルが 1 応答ごとに待つ秒")
    ap.add_argument("--grep", type=int, default=2, help="1 回の実行で呼ぶ文字列検索（ripgrep_search）の回数")
    ap.add_argument("--fulltext", type=int, default=1, help="全文検索（es_search）の回数（道具が無い構成では飛ばす）")
    ap.add_argument("--names", type=int, default=1, help="名前の検索（name_lookup）の回数")
    ap.add_argument("--timeout", type=float, default=600.0, help="1 ターンの上限の秒")
    ap.add_argument("--settle", type=float, default=3.0, help="段と段の間に置く秒")
    ap.add_argument("--out", default=None, help="生の値（JSON と 1 秒ごとの CSV）を書くフォルダ")
    return ap.parse_args(argv)


def _meta(args, levels: list[int], worker: bool, codex: str, global_limit: int, window_py: str) -> dict:
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    branch = subprocess.run(["git", "-C", str(ROOT), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    from sherpa.mcp_http import limits
    return {"枝のコミット": f"{branch or '(detached)'} {head}", "Codex CLI": codex,
            "同時の数": ",".join(map(str, levels)),
            "回答のワーカー": f"あり（{WORKER_MODULE}）" if worker else "なし（回答は API のプロセスの中）",
            "偽のモデル": f"1 応答ごとに {args.delay:g} 秒待つ・文字列検索 {args.grep}・全文検索 {args.fulltext}・"
                     f"名前の検索 {args.names}・最後に文字の回答・子エージェントなし",
            "同時の上限": f"1 人 2（既定・利用者ごとに 1 件）・全体 {global_limit}（台本が専用の DB に設定）",
            "道具の窓口": f"同時に通す上限 {limits.max_inflight()}・プール {limits.pool_size()}・rg {limits.rg_max()}（既定）・"
                     f"Python {window_py}",
            "資料フォルダ": f"{WORLD}（開発用の資料）・DB {LOAD_DB}"}


def _codex_version(env: dict) -> str:
    path = shutil.which("codex", path=env.get("PATH"))
    if not path:
        return "(PATH に codex がありません)"
    out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=15, env=env)
    return f"{(out.stdout or out.stderr).strip()}（{path}）"


def _leftovers(seen: set[tuple[int, str]]) -> list[int]:
    """測っている間に見た子のうち、同じ pid・同じ起動時刻のまま今も居るもの（番号が使い回された別のプロセスは数えない）。"""
    return sorted(pid for pid, _ in seen & parse_identities(_ps("pid=,lstart=")))


def _write_out(out_dir: str, result: dict, csv_rows: list) -> None:
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    (d / "answer_load.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    with open(d / "answer_load_ps.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["level", "t_sec", "category", "procs", "rss_kb", "cpu_sec_total"])
        w.writerows(csv_rows)


def _start_all(ctx: dict, env: dict, workdir: Path, worker: bool) -> str | None:
    """窓口 → API → 回答のワーカー（あれば）の順に起こす。起こせなければ理由を返す。"""
    why = ctx["window"].start()
    if why:
        return f"道具の窓口を起こせませんでした: {why}"
    me = str(Path(__file__).resolve())
    ctx["api"] = Child("API", [sys.executable, me, "--serve-api", str(ctx["port"])], env, workdir / "api.log")
    ctx["api"].start()
    why = _wait_http(ctx["port"], ctx["api"])
    if why:
        return why
    if worker:
        ctx["worker"] = Child("回答のワーカー", [sys.executable, me, "--serve-worker"], env, workdir / "worker.log")
        ctx["worker"].start()
        return _wait_worker(ctx["worker"])
    return None


def worker_ready(rows: list[dict], pid: int, version: str | None) -> bool:
    """心拍の表（役割 `answer` の新しい行）に、起こしたワーカーの pid・同じ版・止まる途中でない行があるか。"""
    return any(r.get("pid") == pid and r.get("state") != "stopping" and r.get("app_version") == version for r in rows)


def _wait_worker(child: Child) -> str | None:
    """起こした回答のワーカーが心拍の表に載るまで待つ（受付が同じ版の生きているワーカーを探すのと同じ表）。上限を過ぎたら理由を返す。"""
    from sherpa import app_version
    from sherpa.store import workers
    version = app_version.current()
    deadline = time.monotonic() + WORKER_READY_SEC
    while time.monotonic() < deadline:
        if not child.alive():
            return f"回答のワーカーが起動直後に終わりました: {child.tail()}"
        with contextlib.suppress(Exception):
            if worker_ready(workers.list_live("answer"), child.proc.pid, version):
                return None
        time.sleep(0.5)
    return f"回答のワーカーが {WORKER_READY_SEC:.0f} 秒以内に心拍の表に載りませんでした（版 {version}）: {child.tail()}"


def _stop_all(ctx: dict, problems: list) -> None:
    """ワーカー → API → 窓口の順に止め、測っている間に見た子が残っていないかを見る。"""
    for key, label in (("worker", "回答のワーカー"), ("api", "API"), ("window", "道具の窓口")):
        if ctx.get(key) is not None and not stop_group(ctx[key].proc, ctx[key].pgid):
            problems.append(f"{label} のプロセスグループを止めきれませんでした")
    left = _leftovers(ctx["child_keys"])
    if left:
        problems.append(f"子のプロセスが残っています（pid {left}）")
        for pid in left:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def main(argv=None) -> int:
    args = _args(argv)
    levels = [int(x) for x in args.levels.split(",") if x.strip()]
    sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parent)]
    import mcp_http_live_check as live
    if not live.WINDOW_PYTHON.exists():
        live.WINDOW_PYTHON = Path(sys.executable)   # `scripts/run-mcp.sh` と同じ `.venv` の Python
    global_limit = max(8, max(levels))
    if global_limit > 64:
        print("[NG ] 同時の数は 64 までです（全体の上限の設定の範囲）")
        return 1
    worker = importlib.util.find_spec(WORKER_MODULE) is not None
    problems: list[str] = []
    csv_rows: list = []
    levels_out: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="answer-load-") as tmp, \
            FakeModel(args.delay, args.grep, args.fulltext, args.names) as fake:
        workdir = Path(tmp)
        (workdir / "users").mkdir()
        (workdir / "codex-home").mkdir()
        env = _child_env(workdir, live._free_port())
        os.environ.clear()
        os.environ.update(env)   # 守ること: 窓口とこのプロセスの DB の接続も専用の DB・一時の置き場へ向ける
        _ensure_db()
        _prepare_db(fake.base_url, max(levels), global_limit)
        ctx = {"port": live._free_port(), "timeout": args.timeout, "fake": fake, "csv": csv_rows, "child_keys": set(),
               "api": None, "worker": None,
               "window": live.Window(int(env["SHERPA_MCP_HTTP_PORT"]), workdir)}
        meta = _meta(args, levels, worker, _codex_version(env), global_limit, str(live.WINDOW_PYTHON))
        try:
            why = _start_all(ctx, env, workdir, worker)
            if why:
                problems.append(why)
            else:
                for n in levels:
                    levels_out.append(_run_level(n, ctx, problems))
                    time.sleep(args.settle)
        finally:
            _stop_all(ctx, problems)
        if fake.missing:
            meta["偽のモデルが飛ばした道具"] = ", ".join(sorted(fake.missing)) + "（tools の一覧に無かった）"
    print(render_table(meta, levels_out))
    if args.out:
        _write_out(args.out, {"meta": meta, "levels": levels_out, "problems": problems}, csv_rows)
    print("NG:\n  " + "\n  ".join(problems) if problems else "NG なし（時間と資源の数字は合否にしない）")
    return 1 if problems else 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve-api":
        sys.path.insert(0, str(ROOT))
        _serve_api(int(sys.argv[2]))
    elif len(sys.argv) == 2 and sys.argv[1] == "--serve-worker":
        sys.path.insert(0, str(ROOT))
        _serve_worker()
    else:
        sys.exit(main())
